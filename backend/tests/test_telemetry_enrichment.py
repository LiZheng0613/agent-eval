"""ARCH-006 外部底座抽象、双轨冷盘合并与异步回填调度测试。"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from types import SimpleNamespace
from typing import Any, ClassVar, Self

import httpx
import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.orm import selectinload

from billing_qa.core.asset_scope import resolve_l2_by_code
from billing_qa.core.net_guard import SSRFBlockedError
from billing_qa.db.base import now
from billing_qa.db.session import SessionLocal, open_bypass_session, open_scoped_session
from billing_qa.models.environment import Environment
from billing_qa.models.execution import ExecutionRecord, JudgeResult, TurnTrace
from billing_qa.models.gold_query import FactResult
from billing_qa.models.telemetry_provider import TelemetryProvider
from billing_qa.models.test_case import TestCase as CaseModel
from billing_qa.models.test_case import TestCaseRevision
from billing_qa.models.workspace import Project
from billing_qa.services.engine.context import ExecutionContext
from billing_qa.services.engine.executor import (
    CaseExecutor,
    RunOutcome,
    _ExecutionFence,
    _RunProgress,
)
from billing_qa.services.revision.snapshot import build_snapshot
from billing_qa.services.storage.hydrate import hydrate_execution_detail
from billing_qa.services.storage.trace_store import trace_store
from billing_qa.services.telemetry import runner as telemetry_runner
from billing_qa.services.telemetry.base import (
    DataQueryTrace,
    TelemetryCollectContext,
    TelemetryCollectResult,
    TelemetryProviderContractTest,
    TelemetryTrackPayload,
    TurnInputSnapshot,
    TurnTelemetryPatch,
)
from billing_qa.services.telemetry.client import managed_client
from billing_qa.services.telemetry.registry import (
    create_telemetry_provider,
    register_telemetry_provider,
)
from billing_qa.services.telemetry.scheduler import (
    _commit_result,
    run_telemetry_backfill,
)

# 记录真实收口实现：部分测试夹具会 patch _complete 跳过裁判，需要还原以覆盖收口。
_REAL_COMPLETE = CaseExecutor._complete


# ---------------------------------------------------------------------- #
# 轻量 Mock HTTP 服务
# ---------------------------------------------------------------------- #
class MockApp:
    def __init__(self) -> None:
        self.routes: dict[str, Any] = {}
        self.calls: dict[str, int] = {}
        self.records: list[dict[str, Any]] = []
        self.state: dict[str, Any] = {}


async def _start_app(app: MockApp) -> tuple[asyncio.AbstractServer, str]:
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw_head = await reader.readuntil(b"\r\n\r\n")
            head, _, rest = raw_head.partition(b"\r\n\r\n")
            lines = head.decode("latin-1").split("\r\n")
            method, target, _ = lines[0].split(" ", 2)
            path = target.split("?", 1)[0]
            headers: dict[str, str] = {}
            for line in lines[1:]:
                key, _, value = line.partition(":")
                headers[key.strip().lower()] = value.strip()
            length = int(headers.get("content-length", "0") or 0)
            body = rest
            while len(body) < length:
                body += await reader.read(length - len(body))
            payload = json.loads(body) if body else {}
            app.calls[path] = app.calls.get(path, 0) + 1
            app.records.append({"method": method, "path": path, "body": payload})
            handler = app.routes.get(path)
            if handler is None:
                status, response, response_headers = 404, {"error": "not found"}, {}
            else:
                outcome = handler(payload, app)
                if asyncio.iscoroutine(outcome):
                    outcome = await outcome
                if len(outcome) == 3:
                    status, response, response_headers = outcome
                else:
                    status, response = outcome
                    response_headers = {}
            raw = json.dumps(response).encode("utf-8")
            header_lines = [
                f"HTTP/1.1 {status} OK\r\nContent-Type: application/json\r\n",
                f"Content-Length: {len(raw)}\r\nConnection: close\r\n",
            ]
            for header_name, header_value in (response_headers or {}).items():
                values = header_value if isinstance(header_value, (list, tuple)) else [header_value]
                for value in values:
                    header_lines.append(f"{header_name}: {value}\r\n")
            writer.write(("".join(header_lines) + "\r\n").encode("latin-1") + raw)
            await writer.drain()
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    return server, f"http://127.0.0.1:{port}"


def _gde_config() -> dict[str, Any]:
    return {
        "sync_session_step": {
            "enabled": True,
            "method": "GET",
            "path": "/api/session/list",
            "query_params": {"sessionId": "{{session_id}}"},
            "turns_array_path": "$.data.items[*]",
            "turn_match_by": "index_or_query",
            "track_key": "session_sync",
            "track_label": "底座会话实时链",
            "field_mapping": {
                "model_thinking": "$.thinking",
                "nodes": "$.steps[*]",
                "data_queries_rule": {
                    "from_nodes_where": "$.kind in ['SQL', 'CYPHER']",
                    "statement_path": "$.input.query",
                    "result_path": "$.output",
                },
            },
        },
        "async_detail_pipeline": {
            "enabled": True,
            "track_key": "detail_async",
            "track_label": "底座深度异步链",
            "search_step": {
                "method": "POST",
                "path": "/api/trace/query-list",
                "body": {"agentCode": "{{binding.agent_code}}"},
                "items_path": "$.data.records[*]",
            },
            "filter_match_rules": {
                "strategy": "ALL_MATCH",
                "predicates": [
                    {
                        "item_field": "$.userQuery",
                        "equals_turn_field": "query",
                        "normalize": "trim",
                    }
                ],
            },
            "detail_step": {
                "method": "GET",
                "path": "/api/trace/detail",
                "query_params": {"traceId": "{{matched.traceId}}"},
                "field_mapping": {
                    "model_thinking": "$.data.reasoningContent",
                    "nodes": "$.data.spans[*]",
                    "data_queries_path": "$.data.dbExecutions[*]",
                    "data_query_schema": {
                        "engine": "$.engine",
                        "tool_name": "$.toolName",
                        "statement": "$.script",
                        "params": "$.params",
                        "status": "$.status",
                        "latency_ms": "$.costMs",
                        "columns": "$.result.columns",
                        "rows": "$.result.rows",
                        "raw_result": "$.result",
                    },
                },
            },
        },
    }


def _gde_routes(app: MockApp) -> None:
    def session_list(payload: dict[str, Any], state: MockApp):
        items = []
        for query in state.state.get("queries", []):
            items.append(
                {
                    "userQuery": query,
                    "thinking": "实时思考摘要",
                    "steps": [
                        {
                            "id": "s1",
                            "kind": "SQL",
                            "name": "bill_sql",
                            "input": {"query": "SELECT amount FROM bill", "params": {"id": 1}},
                            "output": {"columns": ["amount"], "rows": [[100]]},
                        },
                        {
                            "id": "s2",
                            "kind": "CYPHER",
                            "name": "bill_cypher",
                            "input": {"query": "MATCH (n) RETURN n"},
                            "output": {"columns": ["n"], "rows": [["node-a"]]},
                        },
                    ],
                }
            )
        return 200, {"data": {"items": items}}

    def query_list(payload: dict[str, Any], state: MockApp):
        calls = state.calls.get("/api/trace/query-list", 0)
        if calls <= 2:
            return 200, {"data": {"records": []}}
        return 200, {
            "data": {
                "records": [
                    {"traceId": "trace-1", "userQuery": q}
                    for q in state.state.get("queries", [])
                ]
            }
        }

    def detail(payload: dict[str, Any], state: MockApp):
        return 200, {
            "data": {
                "reasoningContent": "深度思考：先查账再汇总",
                "spans": [
                    {"id": "n1", "kind": "PLAN", "name": "plan", "status": "OK"},
                    {"id": "n2", "kind": "SQL", "name": "sql", "status": "OK", "costMs": 12},
                ],
                "dbExecutions": [
                    {
                        "engine": "SQL",
                        "toolName": "query_bill",
                        "script": "SELECT amount FROM bill WHERE id = 1",
                        "params": {"id": 1},
                        "status": "SUCCESS",
                        "costMs": 42,
                        "result": {"columns": ["amount"], "rows": [[100], [200]]},
                    },
                    {
                        "engine": "CYPHER",
                        "toolName": "query_graph",
                        "script": "MATCH (n:Bill) RETURN n",
                        "params": {},
                        "status": "SUCCESS",
                        "costMs": 86,
                        "result": {"columns": ["n"], "rows": [["node-a"], ["node-b"]]},
                    },
                ],
            }
        }

    app.routes["/api/session/list"] = session_list
    app.routes["/api/trace/query-list"] = query_list
    app.routes["/api/trace/detail"] = detail


# ---------------------------------------------------------------------- #
# 资产搭建 / 清理
# ---------------------------------------------------------------------- #
async def _create_stack(
    *,
    target_url: str,
    gde_url: str,
    sync_timeout: float = 2.0,
    async_enabled: bool = True,
) -> dict[str, int]:
    suffix = uuid.uuid4().hex[:8]
    async with SessionLocal() as db:
        provider = TelemetryProvider(
            code=f"TELEM-{suffix}",
            name="pytest GDE 底座",
            provider_type="GENERIC_HTTP",
            base_url=gde_url,
            auth_config=None,
            sync_timeout_seconds=sync_timeout,
            async_retry_delays=[0.001, 0.001, 0.001, 0.001],
            collector_config=_gde_config(),
            is_active=True,
        )
        db.add(provider)
        await db.flush()
        env = Environment(
            code=f"TELEM-ENV-{suffix}",
            name="pytest 遥测环境",
            base_url=target_url,
            health_path="/health",
            api_method="POST",
            api_path="/chat",
            headers_template=None,
            body_template={"query": "{{query}}", "sessionId": "{{session_id}}"},
            is_stream=False,
            extractors={
                "final_answer": "$.answer",
                "session_id": "$.sessionId",
                "tool_calls": "$.tool_calls",
                "generated_sql": "$.sql",
                "raw_db_data": "$.rows",
            },
            telemetry_provider_id=provider.id,
            telemetry_binding={
                "agent_code": "bill-qa",
                "sync_enabled": True,
                "async_enabled": async_enabled,
            },
            timeout_seconds=5.0,
            verify_ssl=False,
            is_active=True,
        )
        db.add(env)
        await db.flush()
        case = CaseModel(
            code=f"TELEM-CASE-{suffix}",
            name="pytest 遥测用例",
            case_type="SINGLE",
            status="ACTIVE",
            query="本月账单是多少",
            environment_id=env.id,
            current_version=1,
        )
        db.add(case)
        await db.flush()
        snapshot = build_snapshot(case)
        db.add(
            TestCaseRevision(
                case_id=case.id,
                version=1,
                change_type="CREATE",
                operator="pytest",
                summary="pytest telemetry",
                snapshot=snapshot,
            )
        )
        await db.commit()
        return {
            "provider_id": int(provider.id),
            "env_id": int(env.id),
            "case_id": int(case.id),
            "version": 1,
        }


async def _cleanup_stack(stack: dict[str, int], execution_id: int | None = None) -> None:
    async with SessionLocal() as db:
        if execution_id is not None:
            await db.execute(delete(FactResult).where(FactResult.execution_id == execution_id))
            await db.execute(delete(JudgeResult).where(JudgeResult.execution_id == execution_id))
            await db.execute(delete(TurnTrace).where(TurnTrace.execution_id == execution_id))
            await db.execute(delete(ExecutionRecord).where(ExecutionRecord.id == execution_id))
        await db.execute(delete(TestCaseRevision).where(TestCaseRevision.case_id == stack["case_id"]))
        await db.execute(delete(CaseModel).where(CaseModel.id == stack["case_id"]))
        await db.execute(delete(Environment).where(Environment.id == stack["env_id"]))
        await db.execute(
            delete(TelemetryProvider).where(TelemetryProvider.id == stack["provider_id"])
        )
        await db.commit()


def _fake_complete():
    async def complete(self, ctx, snapshot, conversation, wall_ms):
        return RunOutcome(
            status="PASS",
            pass_flag=True,
            total_score=100.0,
            termination_status="COMPLETED",
            turns_used=len(conversation.records),
            latency_ms=wall_ms,
            ttft_ms=1.0,
            simulator_tokens=0,
            judge_tokens=0,
            rule_result=None,
            judge_result=None,
            judges=[],
            grading_mode="LEGACY",
        )

    return complete


@pytest.fixture
async def stack(monkeypatch):
    app = MockApp()
    app.state["queries"] = ["本月账单是多少"]
    _gde_routes(app)
    server, gde_url = await _start_app(app)

    target = MockApp()

    def chat(payload: dict[str, Any], state: MockApp):
        return 200, {
            "answer": "本月账单 100 元",
            "sessionId": "sess-1",
            "tool_calls": [{"name": "query_bill"}],
            "sql": "SELECT 1",
            "rows": {"total": 100},
        }

    target.routes["/chat"] = chat
    target_server, target_url = await _start_app(target)

    async def fake_load(db, snapshot, default_environment_id=None):
        env_id = default_environment_id or snapshot.get("environment_id")
        env = (
            await db.execute(
                select(Environment)
                .options(selectinload(Environment.variables))
                .where(Environment.id == env_id)
            )
        ).scalar_one()
        from billing_qa.services.adapter.target_api import EnvContext

        return ExecutionContext(
            env=EnvContext.from_orm(env),
            simulator_model=None,
            judge_models=[],
            simulator_prompt="",
            simulator_prompt_version=None,
            judge_prompt="",
            judge_prompt_version=None,
            judge_strategy="AVG",
            pass_threshold=60.0,
        )

    monkeypatch.setattr(
        "billing_qa.services.engine.executor.load_execution_context", fake_load
    )
    monkeypatch.setattr(CaseExecutor, "_complete", _fake_complete())
    try:
        yield {
            "gde": app,
            "target": target,
            "gde_url": gde_url,
            "target_url": target_url,
        }
    finally:
        server.close()
        target_server.close()
        await server.wait_closed()
        await target_server.wait_closed()


async def _execute(stack_info: dict[str, Any], created: dict[str, int]) -> int:
    return await CaseExecutor().execute(
        case_id=created["case_id"],
        case_version=created["version"],
        snapshot={
            "case_type": "SINGLE",
            "query": "本月账单是多少",
            "environment_id": created["env_id"],
            "request_variables": {"userid": "u_alice"},
            "grading_mode": "LEGACY",
        },
        source="DEBUG",
    )


# ---------------------------------------------------------------------- #
# 1) 真实 PG RLS 下的 L2 三层解析
# ---------------------------------------------------------------------- #
@pytest.mark.postgres_rls
async def test_telemetry_provider_l2_three_layer_under_rls() -> None:
    async with open_bypass_session() as db:
        project_a = (
            await db.execute(select(Project).where(Project.code == "ask-bill-dev"))
        ).scalar_one()
        project_b = (
            await db.execute(select(Project).where(Project.code == "ask-bill-qa"))
        ).scalar_one()
        domain_id = int(project_a.domain_id)
        ids: list[int] = []
        for project_id, domain in (
            (None, None),
            (None, domain_id),
            (int(project_a.id), None),
        ):
            provider = TelemetryProvider(
                code="gde-shared",
                name=f"底座 {project_id}-{domain}",
                provider_type="GENERIC_HTTP",
                base_url="https://gde.example.com",
                collector_config={},
                project_id=project_id,
                domain_id=domain,
            )
            db.add(provider)
            await db.flush()
            ids.append(int(provider.id))
        await db.commit()
    try:
        async with open_scoped_session(int(project_a.id), domain_id=domain_id) as db:
            resolved = await resolve_l2_by_code(
                db,
                TelemetryProvider,
                TelemetryProvider.code,
                "gde-shared",
                project_id=int(project_a.id),
                domain_id=domain_id,
            )
            assert resolved is not None and resolved.project_id == int(project_a.id)
        async with open_scoped_session(int(project_b.id), domain_id=domain_id) as db:
            visible = (
                await db.execute(
                    select(TelemetryProvider.id).where(
                        TelemetryProvider.code == "gde-shared"
                    )
                )
            ).scalars().all()
            assert sorted(visible) == sorted([ids[0], ids[1]])
            resolved = await resolve_l2_by_code(
                db,
                TelemetryProvider,
                TelemetryProvider.code,
                "gde-shared",
                project_id=int(project_b.id),
                domain_id=domain_id,
            )
            assert resolved is not None and resolved.project_id is None
            assert resolved.domain_id == domain_id
            # 阶段私有（项目 A）对项目 B 完全不可见，低权限账号也受 RLS 硬隔离
            assert ids[2] not in visible
    finally:
        async with open_bypass_session() as db:
            await db.execute(delete(TelemetryProvider).where(TelemetryProvider.id.in_(ids)))
            await db.commit()


# ---------------------------------------------------------------------- #
# 2) 阶段 A/B 双轨共存 + 多次 SQL/Cypher + 原同步字段不被覆盖
# ---------------------------------------------------------------------- #
async def test_stage_a_and_b_dual_tracks_do_not_overwrite(stack) -> None:
    created = await _create_stack(
        target_url=stack["target_url"], gde_url=stack["gde_url"]
    )
    execution_id = await _execute(stack, created)
    try:
        async with SessionLocal() as db:
            record = await db.get(ExecutionRecord, execution_id)
            assert record is not None
            assert record.status == "PASS"
            assert record.telemetry_status == "PARTIAL"
            assert record.telemetry_next_retry_at is not None
            turns = (
                (
                    await db.execute(
                        select(TurnTrace)
                        .where(TurnTrace.execution_id == execution_id)
                        .order_by(TurnTrace.turn_index)
                    )
                )
                .scalars()
                .all()
            )
            await hydrate_execution_detail(db, record, turns)
            first_tracks = turns[0].telemetry_tracks
            assert "session_sync" in first_tracks
            sync_track = first_tracks["session_sync"]
            engines = [item["engine"] for item in sync_track["data_queries"]]
            assert "SQL" in engines and "CYPHER" in engines
            baseline = {
                "query": turns[0].query,
                "final_answer": turns[0].final_answer,
                "tool_calls": turns[0].tool_calls,
                "generated_sql": turns[0].generated_sql,
                "raw_db_data": turns[0].raw_db_data,
                "status": record.status,
                "pass_flag": record.pass_flag,
                "total_score": record.total_score,
            }
            # 第一次 / 第二次异步查询列表为空 -> RETRY_LATER，第三次补全
            for expected_attempts, expected_status in ((1, "PENDING"), (2, "PENDING")):
                async with SessionLocal() as db:
                    await db.execute(
                        ExecutionRecord.__table__.update()
                        .where(ExecutionRecord.id == execution_id)
                        .values(telemetry_next_retry_at=now())
                    )
                    await db.commit()
                await run_telemetry_backfill()
                async with SessionLocal() as db:
                    current = await db.get(ExecutionRecord, execution_id)
                    assert current.telemetry_attempts == expected_attempts
                    assert current.telemetry_status == expected_status
            async with SessionLocal() as db:
                await db.execute(
                    ExecutionRecord.__table__.update()
                    .where(ExecutionRecord.id == execution_id)
                    .values(telemetry_next_retry_at=now())
                )
                await db.commit()
            await run_telemetry_backfill()
        async with SessionLocal() as db:
            record = await db.get(ExecutionRecord, execution_id)
            assert record.telemetry_status == "ENRICHED"
            turns = (
                (
                    await db.execute(
                        select(TurnTrace)
                        .where(TurnTrace.execution_id == execution_id)
                        .order_by(TurnTrace.turn_index)
                    )
                )
                .scalars()
                .all()
            )
            await hydrate_execution_detail(db, record, turns)
            tracks = turns[0].telemetry_tracks
            assert set(tracks) == {"session_sync", "detail_async"}
            detail = tracks["detail_async"]
            assert detail["model_thinking"] == "深度思考：先查账再汇总"
            assert len(detail["data_queries"]) == 2
            query_by_engine = {item["engine"]: item for item in detail["data_queries"]}
            assert query_by_engine["SQL"]["columns"] == ["amount"]
            assert query_by_engine["SQL"]["rows"] == [[100], [200]]
            assert query_by_engine["SQL"]["row_count"] == 2
            assert query_by_engine["CYPHER"]["rows"] == [["node-a"], ["node-b"]]
            # 同步轨道完整留存，不被异步轨道覆盖
            assert "session_sync" in tracks
            assert baseline["query"] == turns[0].query
            assert baseline["final_answer"] == turns[0].final_answer
            assert baseline["tool_calls"] == turns[0].tool_calls
            assert baseline["generated_sql"] == turns[0].generated_sql
            assert baseline["raw_db_data"] == turns[0].raw_db_data
            assert baseline["status"] == record.status
            assert baseline["pass_flag"] == record.pass_flag
            assert baseline["total_score"] == record.total_score
    finally:
        await _cleanup_stack(created, execution_id)


# ---------------------------------------------------------------------- #
# 3) 阶段 A 超时不阻塞判分
# ---------------------------------------------------------------------- #
async def test_stage_a_timeout_does_not_block_grading(monkeypatch, stack) -> None:
    async def slow_session(payload, state):
        await asyncio.sleep(3)
        return 200, {"data": {"items": []}}

    stack["gde"].routes["/api/session/list"] = slow_session
    created = await _create_stack(
        target_url=stack["target_url"],
        gde_url=stack["gde_url"],
        sync_timeout=1.0,
    )
    started = time.perf_counter()
    execution_id = await _execute(stack, created)
    elapsed = time.perf_counter() - started
    try:
        async with SessionLocal() as db:
            record = await db.get(ExecutionRecord, execution_id)
            assert record.status == "PASS"
            assert record.pass_flag is True
            assert record.telemetry_status == "PENDING"
            assert record.telemetry_next_retry_at is not None
        assert elapsed < 8.0
    finally:
        await _cleanup_stack(created, execution_id)


# ---------------------------------------------------------------------- #
# 4) 围栏：reclaim_count 变化立即丢弃过期回填
# ---------------------------------------------------------------------- #
async def test_stale_backfill_discarded_by_reclaim_fence(stack) -> None:
    created = await _create_stack(
        target_url=stack["target_url"],
        gde_url=stack["gde_url"],
        async_enabled=True,
    )
    execution_id = await _execute(stack, created)
    try:
        async with SessionLocal() as db:
            record = await db.get(ExecutionRecord, execution_id)
            project = await db.get(Project, record.project_id)
            result = TelemetryCollectResult.complete(
                [TurnTelemetryPatch(turn_index=1, tracks={})]
            )
            accepted = await _commit_result(
                execution_id=execution_id,
                project_id=int(record.project_id),
                stage=record.project_stage,
                domain_id=project.domain_id if project else None,
                domain_code=None,
                expected_reclaim_count=int(record.reclaim_count or 0) + 5,
                expected_status=str(record.telemetry_status),
                result=result,
                provider_id=created["provider_id"],
                trace_ref=record.trace_blob_ref,
            )
            assert accepted is False
            refreshed = await db.get(ExecutionRecord, execution_id)
            assert refreshed.telemetry_status == record.telemetry_status
    finally:
        await _cleanup_stack(created, execution_id)


# ---------------------------------------------------------------------- #
# 4b) P1-4：阶段 A 冷盘写入受租约围栏保护（租约被回收后丢弃旧 Worker 补丁）
# ---------------------------------------------------------------------- #
async def test_stage_a_telemetry_discarded_after_lease_reclaimed(stack) -> None:
    created = await _create_stack(
        target_url=stack["target_url"], gde_url=stack["gde_url"]
    )
    execution_id = await _execute(stack, created)
    try:
        async with SessionLocal() as db:
            record = await db.get(ExecutionRecord, execution_id)
            project_id = int(record.project_id)
            trace_ref = record.trace_blob_ref
            task_id = record.task_id
            assert trace_ref
            # 模拟「旧 Worker 正在执行阶段 A」：记录仍由 worker-old / reclaim=0 持有
            await db.execute(
                update(ExecutionRecord)
                .where(ExecutionRecord.id == execution_id)
                .values(
                    status="RUNNING",
                    claimed_by_worker_id="worker-old",
                    reclaim_count=0,
                )
            )
            await db.commit()

        executor = CaseExecutor()
        old_progress = _RunProgress(
            fence=_ExecutionFence(worker_id="worker-old", reclaim_count=0),
            task_id=task_id,
            trace_ref=trace_ref,
        )
        # 围栏一致时正常落盘（避免修复变成“一律拒写”）
        await executor._save_telemetry_payload(
            execution_id=execution_id,
            project_id=project_id,
            trace_ref=trace_ref,
            progress=old_progress,
            payload={
                "turns": {
                    "1": {
                        "telemetry_tracks": {
                            "stage_a_track": {"track_key": "stage_a_track"}
                        }
                    }
                }
            },
        )
        data = await trace_store.read_execution_trace(
            project_id=project_id, ref=trace_ref
        )
        assert "stage_a_track" in data["turns"]["1"]["telemetry_tracks"]

        # 租约被回收重排：worker 变化且 reclaim_count 单调 +1
        async with SessionLocal() as db:
            await db.execute(
                update(ExecutionRecord)
                .where(ExecutionRecord.id == execution_id)
                .values(claimed_by_worker_id="worker-new", reclaim_count=1)
            )
            await db.commit()
        # 新持有方写入自己的合法轨道
        await trace_store.save_execution_trace(
            project_id=project_id,
            execution_id=execution_id,
            task_id=task_id,
            trace_ref=trace_ref,
            payload={
                "turns": {
                    "1": {
                        "telemetry_tracks": {
                            "new_owner_track": {"track_key": "new_owner_track"}
                        }
                    }
                }
            },
            merge=True,
        )
        # 旧 Worker 迟到的阶段 A 补丁必须被丢弃，不得污染新持有方冷盘
        await executor._save_telemetry_payload(
            execution_id=execution_id,
            project_id=project_id,
            trace_ref=trace_ref,
            progress=old_progress,
            payload={
                "turns": {
                    "1": {
                        "telemetry_tracks": {
                            "stale_track": {"track_key": "stale_track"}
                        }
                    }
                }
            },
        )
        data = await trace_store.read_execution_trace(
            project_id=project_id, ref=trace_ref
        )
        tracks = data["turns"]["1"]["telemetry_tracks"]
        assert "stale_track" not in tracks, "旧 Worker 的阶段 A 补丁被丢弃"
        assert "new_owner_track" in tracks
    finally:
        await _cleanup_stack(created, execution_id)


# ---------------------------------------------------------------------- #
# 5) 自定义 Python SPI + 契约基类
# ---------------------------------------------------------------------- #
@register_telemetry_provider
class _RecordingProvider(TelemetryProviderContractTest):
    provider_type = "TEST_RECORDING"
    display_name = "录制样本测试插件"
    config_schema: ClassVar[dict[str, Any]] = {}

    async def health_check(self, client, config):
        return True, "ok"

    async def collect_session_sync(self, ctx: TelemetryCollectContext):
        return TelemetryCollectResult.complete()

    async def collect_turns_async(self, ctx: TelemetryCollectContext):
        patch = TurnTelemetryPatch(
            turn_index=1,
            tracks={
                "custom_track": TelemetryTrackPayload(
                    track_key="custom_track",
                    track_label="录制轨道",
                    model_thinking="thinking",
                    data_queries=[
                        DataQueryTrace(
                            seq=1,
                            engine="SQL",
                            tool_name="sql",
                            statement="SELECT 1",
                            status="SUCCESS",
                            columns=["a"],
                            rows=[[1]],
                            row_count=1,
                        )
                    ],
                )
            },
        )
        return TelemetryCollectResult.complete([patch])


async def test_custom_spi_and_contract_helper() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True})

    provider = create_telemetry_provider("TEST_RECORDING", {})
    assert isinstance(provider, _RecordingProvider)
    async with httpx.AsyncClient(
        base_url="http://test", transport=httpx.MockTransport(handler)
    ) as client:
        ctx = TelemetryCollectContext(
            execution_id=1,
            trace_uid="trace",
            project_id=1,
            session_id="sess",
            started_at=now(),
            finished_at=now(),
            hook_variables={},
            request_variables={},
            binding_config={},
            provider_config={},
            turns=(
                TurnInputSnapshot(
                    turn_index=1,
                    query="q",
                    final_answer="a",
                    session_id="sess",
                    started_at=now(),
                    finished_at=now(),
                ),
            ),
            http_client=client,
        )
        result = await provider.collect_turns_async(ctx)
    assert result.status == "COMPLETE"
    track = _RecordingProvider.assert_track(result.patches[0], "custom_track")
    assert track.model_thinking == "thinking"
    _RecordingProvider.assert_data_query_fields(track.data_queries[0])


# ---------------------------------------------------------------------- #
# 6) SSRF 拦截
# ---------------------------------------------------------------------- #
async def test_managed_client_blocks_ssrf() -> None:
    with pytest.raises(SSRFBlockedError):
        async with managed_client(base_url="http://169.254.169.254"):
            pass


# ---------------------------------------------------------------------- #
# 7) 故障注入：调度循环不崩溃，状态收敛
# ---------------------------------------------------------------------- #
async def test_scheduler_survives_plugin_failure(monkeypatch, stack) -> None:
    created = await _create_stack(
        target_url=stack["target_url"], gde_url=stack["gde_url"]
    )
    execution_id = await _execute(stack, created)
    try:
        async def boom(*args, **kwargs):
            raise RuntimeError("injected plugin failure")

        monkeypatch.setattr(telemetry_runner, "collect_turns_async", boom)
        async with SessionLocal() as db:
            await db.execute(
                ExecutionRecord.__table__.update()
                .where(ExecutionRecord.id == execution_id)
                .values(telemetry_next_retry_at=now())
            )
            await db.commit()
        processed = await run_telemetry_backfill()
        assert processed >= 1
        async with SessionLocal() as db:
            record = await db.get(ExecutionRecord, execution_id)
            assert record.telemetry_status in {"PENDING", "PARTIAL", "FAILED"}
            assert record.telemetry_attempts >= 1
    finally:
        await _cleanup_stack(created, execution_id)


async def test_generic_http_blocks_absolute_path_ssrf() -> None:
    """回归：GENERIC_HTTP 的 path / health_path 渲染后严禁绝对 URL 逃逸覆盖 base_url。"""
    from billing_qa.services.telemetry.generic_http import GenericHttpTelemetryProvider

    called = {"count": 0}

    async def handler(_request: httpx.Request) -> httpx.Response:
        called["count"] += 1
        return httpx.Response(200, json={})

    provider = GenericHttpTelemetryProvider(
        {
            "sync_session_step": {
                "enabled": True,
                "method": "GET",
                "path": "http://169.254.169.254/latest/meta-data",
            }
        }
    )
    async with httpx.AsyncClient(
        base_url="https://telemetry.internal/",
        transport=httpx.MockTransport(handler),
    ) as client:
        ctx = TelemetryCollectContext(
            execution_id=1,
            trace_uid="t",
            project_id=1,
            session_id="s",
            started_at=now(),
            finished_at=now(),
            hook_variables={},
            request_variables={},
            binding_config={},
            provider_config={},
            turns=(
                TurnInputSnapshot(
                    turn_index=1,
                    query="q",
                    final_answer="a",
                    session_id="s",
                    started_at=now(),
                    finished_at=now(),
                ),
            ),
            http_client=client,
        )
        with pytest.raises(SSRFBlockedError):
            await provider.collect_session_sync(ctx)
        with pytest.raises(SSRFBlockedError):
            await provider.health_check(
                client, {"health_path": "//127.0.0.1:8000/secret"}
            )
    assert called["count"] == 0


async def test_telemetry_provider_update_preserves_masked_secrets() -> None:
    """回归：编辑底座仅改非敏感头并回传脱敏 *** 时，不得抹除或覆盖库内真实密文。"""
    from billing_qa.api.v1.telemetry_providers import _encrypt_auth_config
    from billing_qa.services.telemetry.client import decode_auth_config

    stored = _encrypt_auth_config(
        {"token": "REAL-TELEMETRY-SECRET", "headers": {"X-Env": "qa"}}
    )
    updated = _encrypt_auth_config(
        {
            "token_encrypted": "***",
            "headers": {"X-Env": "prod", "X-Region": "cn"},
        },
        existing=stored,
    )
    decoded = decode_auth_config(updated)
    assert decoded["token"] == "REAL-TELEMETRY-SECRET"
    assert decoded["headers"] == {"X-Env": "prod", "X-Region": "cn"}


async def test_refresh_execution_telemetry_rejects_inflight_execution() -> None:
    """回归：在途执行（QUEUED/RUNNING）禁止手工重拉外部调用链，防止与 Worker 竞态。"""
    from billing_qa.api.v1.executions import refresh_execution_telemetry
    from billing_qa.core.exceptions import ConflictError

    class _FakeRecord:
        status = "RUNNING"

    class _FakeDB:
        async def get(self, *_args: Any, **_kwargs: Any) -> Any:
            return _FakeRecord()

    with pytest.raises(ConflictError):
        await refresh_execution_telemetry(1, db=_FakeDB())  # type: ignore[arg-type]


# ---------------------------------------------------------------------- #
# 8) P1-2：异步详情逐轮容错——第 3 轮 404 时前 2 轮轨道仍落盘
# ---------------------------------------------------------------------- #
def _p11_async_config() -> dict[str, Any]:
    return {
        "async_detail_pipeline": {
            "enabled": True,
            "track_key": "detail_async",
            "track_label": "深度链",
            "search_step": {
                "method": "POST",
                "path": "/list",
                "body": {"agentCode": "{{binding.agent_code}}"},
                "items_path": "$.data.records[*]",
            },
            "filter_match_rules": {
                "strategy": "ALL_MATCH",
                "predicates": [
                    {
                        "item_field": "$.userQuery",
                        "equals_turn_field": "query",
                        "normalize": "trim",
                    }
                ],
            },
            "detail_step": {
                "method": "GET",
                "path": "/detail",
                "query_params": {"traceId": "{{matched.traceId}}"},
                "field_mapping": {"model_thinking": "$.data.thinking"},
            },
        }
    }


def _p11_ctx(client: httpx.AsyncClient, turns: int) -> TelemetryCollectContext:
    return TelemetryCollectContext(
        execution_id=1,
        trace_uid="trace",
        project_id=1,
        session_id="sess",
        started_at=now(),
        finished_at=now(),
        hook_variables={},
        request_variables={},
        binding_config={"agent_code": "bill-qa"},
        provider_config={},
        turns=tuple(
            TurnInputSnapshot(
                turn_index=index,
                query=f"q{index}",
                final_answer=f"a{index}",
                session_id="sess",
                started_at=now(),
                finished_at=now(),
            )
            for index in range(1, turns + 1)
        ),
        http_client=client,
    )


async def test_p1_2_async_detail_partial_failure_keeps_successful_patches() -> None:
    from billing_qa.services.telemetry.generic_http import GenericHttpTelemetryProvider

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/list":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "records": [
                            {"traceId": "t1", "userQuery": "q1"},
                            {"traceId": "t2", "userQuery": "q2"},
                            {"traceId": "t3", "userQuery": "q3"},
                        ]
                    }
                },
            )
        trace_id = request.url.params.get("traceId")
        if trace_id == "t3":
            return httpx.Response(404, json={"error": "not found"})
        return httpx.Response(
            200, json={"data": {"thinking": f"thinking-{trace_id}"}}
        )

    provider = GenericHttpTelemetryProvider(_p11_async_config())
    async with httpx.AsyncClient(
        base_url="https://telemetry.internal/",
        transport=httpx.MockTransport(handler),
    ) as client:
        result = await provider.collect_turns_async(_p11_ctx(client, 3))

    assert result.status == "RETRY_LATER"
    # 前 2 轮成功轨道必须保留，第 3 轮失败不丢弃已有成果
    assert [patch.turn_index for patch in result.patches] == [1, 2]
    assert result.patches[0].tracks["detail_async"].model_thinking == "thinking-t1"
    assert result.patches[1].tracks["detail_async"].model_thinking == "thinking-t2"
    assert result.meta is not None
    assert result.meta["turn_errors"][0]["turn_index"] == 3


# ---------------------------------------------------------------------- #
# 9) P1-3：冷盘尺寸预算——超大 raw_payload/rows 截断后仍可解压读取
# ---------------------------------------------------------------------- #
async def test_p1_3_oversized_telemetry_truncated_but_trace_readable(
    monkeypatch, tmp_path
) -> None:
    from billing_qa.services.storage.trace_store import (
        TraceFileStore,
        trim_telemetry_payload,
    )
    from billing_qa.services.telemetry.generic_http import GenericHttpTelemetryProvider

    # 单轨 raw_payload 硬预算：超限替换为截断摘要
    monkeypatch.setattr("billing_qa.core.config.settings.trace_telemetry_track_raw_bytes", 1024)
    provider = GenericHttpTelemetryProvider({})
    bounded = provider._bounded_raw_payload({"blob": "x" * 5000})
    assert bounded["_truncated"] is True
    assert bounded["_original_bytes"] > 1024

    # rows 冷盘安全截断：保留完整 row_count 并标注截断
    monkeypatch.setattr("billing_qa.core.config.settings.trace_telemetry_max_rows", 2)
    rows, row_count, truncated = provider._cap_rows([["r1"], ["r2"], ["r3"]])
    assert rows == [["r1"], ["r2"]]
    assert row_count == 3
    assert truncated is True

    # 总预算裁剪：主 Trace 字段保留，遥测大字段收敛
    huge = {
        "request_payload": {"query": "keep-me"},
        "turns": {
            "1": {
                "telemetry_tracks": {
                    "t": {
                        "track_key": "t",
                        "track_label": "T",
                        "raw_payload": {"blob": "y" * 200000},
                    }
                }
            }
        },
    }
    trimmed = trim_telemetry_payload(huge, 20000)
    assert trimmed["request_payload"] == {"query": "keep-me"}
    assert trimmed["turns"]["1"]["telemetry_tracks"]["t"]["raw_payload"][
        "_truncated"
    ]

    # 真正落盘 → 读取：解压上限内主轨迹与截断遥测均可用
    monkeypatch.setattr("billing_qa.core.config.settings.trace_max_decompressed_bytes", 50000)
    monkeypatch.setattr("billing_qa.core.config.settings.trace_storage_dir", str(tmp_path))
    store = TraceFileStore()
    project_id = 987654
    execution_id = 987654321
    ref = store.build_ref(project_id, execution_id, task_id=None)
    try:
        await store.save_execution_trace(
            project_id=project_id,
            execution_id=execution_id,
            task_id=None,
            payload={
                "request_payload": {"query": "main-trace"},
                "turns": {
                    "1": {
                        "query": "q1",
                        "telemetry_tracks": {
                            "t": {
                                "track_key": "t",
                                "track_label": "T",
                                "raw_payload": {"blob": "z" * 200000},
                                "data_queries": [
                                    {
                                        "seq": 1,
                                        "engine": "SQL",
                                        "tool_name": "sql",
                                        "statement": "SELECT 1",
                                        "rows": [["x"] * 10 for _ in range(500)],
                                        "row_count": 500,
                                    }
                                ],
                            }
                        },
                    }
                },
            },
            merge=False,
        )
        data = await store.read_execution_trace(project_id=project_id, ref=ref)
    finally:
        await store.delete_execution_trace(project_id=project_id, ref=ref)

    assert data is not None
    assert data["request_payload"] == {"query": "main-trace"}
    assert data["turns"]["1"]["query"] == "q1"
    track = data["turns"]["1"]["telemetry_tracks"]["t"]
    assert track["raw_payload"]["_truncated"] is True


# ---------------------------------------------------------------------- #
# 10) P2-1：并发重入识别——attempts 变化后旧快照不得重复推进状态
# ---------------------------------------------------------------------- #
async def test_p2_1_commit_result_rejects_attempt_mismatch(stack) -> None:
    created = await _create_stack(
        target_url=stack["target_url"], gde_url=stack["gde_url"]
    )
    execution_id = await _execute(stack, created)
    try:
        async with SessionLocal() as db:
            record = await db.get(ExecutionRecord, execution_id)
            project = await db.get(Project, record.project_id)
            result = TelemetryCollectResult.complete()
            accepted = await _commit_result(
                execution_id=execution_id,
                project_id=int(record.project_id),
                stage=record.project_stage,
                domain_id=project.domain_id if project else None,
                domain_code=None,
                expected_reclaim_count=int(record.reclaim_count or 0),
                expected_status=str(record.telemetry_status),
                expected_attempts=int(record.telemetry_attempts or 0) + 1,
                result=result,
                provider_id=created["provider_id"],
                trace_ref=record.trace_blob_ref,
            )
            assert accepted is False
            refreshed = await db.get(ExecutionRecord, execution_id)
            assert refreshed.telemetry_status == record.telemetry_status
            assert int(refreshed.telemetry_attempts or 0) == int(
                record.telemetry_attempts or 0
            )
    finally:
        await _cleanup_stack(created, execution_id)


# ---------------------------------------------------------------------- #
# 11) P2-2：绑定底座必须存在、启用且未弃用
# ---------------------------------------------------------------------- #
async def test_p2_2_environment_binding_requires_usable_provider() -> None:
    from billing_qa.api.v1.environments import _assert_telemetry_provider_bindable
    from billing_qa.core.exceptions import ValidationError

    class _FakeDB:
        def __init__(self, row: Any) -> None:
            self._row = row

        async def scalar(self, *_args: Any, **_kwargs: Any) -> Any:
            return self._row

    await _assert_telemetry_provider_bindable(_FakeDB(None), None)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        await _assert_telemetry_provider_bindable(_FakeDB(None), 7)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        await _assert_telemetry_provider_bindable(
            _FakeDB((7, False, None)), 7  # type: ignore[arg-type]
        )
    with pytest.raises(ValidationError):
        await _assert_telemetry_provider_bindable(
            _FakeDB((7, True, now())), 7  # type: ignore[arg-type]
        )
    await _assert_telemetry_provider_bindable(
        _FakeDB((7, True, None)), 7  # type: ignore[arg-type]
    )


# ---------------------------------------------------------------------- #
# 12) P2-13：plugins 目录自动发现（新建文件 + 装饰器即生效）
# ---------------------------------------------------------------------- #
async def test_p2_13_plugin_directory_autodiscovery(
    monkeypatch, tmp_path
) -> None:
    import importlib
    import sys

    from billing_qa.services.telemetry import plugins as plugins_pkg
    from billing_qa.services.telemetry.registry import (
        _PROVIDERS,
        get_provider_class,
    )

    plugin_dir = tmp_path / "plugins"
    plugin_dir.mkdir()
    (plugin_dir / "demo_plugin.py").write_text(
        "from billing_qa.services.telemetry.registry import register_telemetry_provider\n"
        "\n"
        "@register_telemetry_provider\n"
        "class DemoPlugin:\n"
        "    provider_type = 'DEMO_AUTOLOAD'\n"
        "    display_name = 'demo'\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(plugins_pkg, "__path__", [str(plugin_dir)])
    monkeypatch.setattr(plugins_pkg, "_loaded", False)
    module_name = f"{plugins_pkg.__name__}.demo_plugin"
    try:
        plugins_pkg.load_plugins()
        assert get_provider_class("DEMO_AUTOLOAD") is not None
    finally:
        _PROVIDERS.pop("DEMO_AUTOLOAD", None)
        sys.modules.pop(module_name, None)
        importlib.invalidate_caches()


# ---------------------------------------------------------------------- #
# 13) P2-8：auth_config 列表元素递归保留脱敏占位符原密文
# ---------------------------------------------------------------------- #
async def test_p2_8_encrypt_auth_config_list_recursion_preserves_secret() -> None:
    from billing_qa.api.v1.telemetry_providers import _encrypt_auth_config
    from billing_qa.services.telemetry.client import decode_auth_config

    stored = _encrypt_auth_config(
        {"accounts": [{"token": "REAL-LIST-SECRET"}, {"token": "SECOND"}]}
    )
    updated = _encrypt_auth_config(
        {"accounts": [{"token": "***"}, {"token": "SECOND-NEW"}]},
        existing=stored,
    )
    decoded = decode_auth_config(updated)
    assert decoded["accounts"][0]["token"] == "REAL-LIST-SECRET"
    assert decoded["accounts"][1]["token"] == "SECOND-NEW"


# ---------------------------------------------------------------------- #
# 14) 复检 P1：不可再缩减时 trim_telemetry_payload 立即收敛 + 硬上限护栏
# ---------------------------------------------------------------------- #
async def test_trim_telemetry_payload_terminates_cleanly_on_irreducible_main_trace(
    monkeypatch,
) -> None:
    from billing_qa.services.storage import trace_store as ts_module

    calls = {"count": 0}
    real_json_size = ts_module._json_size

    def counting_json_size(obj: Any) -> int:
        calls["count"] += 1
        return real_json_size(obj)

    monkeypatch.setattr(ts_module, "_json_size", counting_json_size)

    huge_main_body = "M" * 60_000
    payload = {
        "turns": {
            "1": {
                "request_payload": {"body": huge_main_body},
                "tool_calls": [{"name": "native", "ok": True}],
                "telemetry_tracks": {
                    "detail_async": {
                        "track_key": "detail_async",
                        "track_label": "底座深度异步链",
                        "status": "READY",
                        "data_queries": [
                            {
                                "seq": 1,
                                "engine": "SQL",
                                "tool_name": "sql",
                                "statement": "SELECT 1",
                                "rows": [[1]],
                            }
                        ],
                        "nodes": [
                            {
                                "node_id": "1",
                                "kind": "TOOL",
                                "name": "n1",
                                "input_data": {"a": "X" * 2000},
                                "output_data": {"b": "Y" * 2000},
                            }
                        ],
                    }
                },
            }
        }
    }
    trimmed = ts_module.trim_telemetry_payload(payload, 2000)
    assert calls["count"] <= 20, f"裁剪循环空转 calls={calls['count']}"
    assert trimmed["turns"]["1"]["request_payload"]["body"] == huge_main_body
    assert trimmed["turns"]["1"]["tool_calls"] == [{"name": "native", "ok": True}]
    assert trimmed["turns"]["1"]["telemetry_tracks"]["detail_async"]["_truncated"] is True


async def test_save_sync_enforces_hard_decompressed_limit(
    monkeypatch, tmp_path
) -> None:
    from billing_qa.core.config import settings
    from billing_qa.services.storage.trace_store import TraceFileStore, TraceStorageError

    monkeypatch.setattr(settings, "trace_max_decompressed_bytes", 1024)
    store = TraceFileStore()
    path = tmp_path / "exec_1.json.zst"
    with pytest.raises(TraceStorageError, match="超过读取上限"):
        store._save_sync(
            path,
            {"turns": {"1": {"request_payload": {"body": "Z" * 5000}}}},
            project_id=1,
            execution_id=1,
            task_id=None,
            merge=False,
        )
    assert not path.exists()


async def test_scheduler_keeps_retryable_status_when_trace_save_fails(
    monkeypatch, stack
) -> None:
    from billing_qa.services.storage.trace_store import TraceStorageError, trace_store
    from billing_qa.services.telemetry.scheduler import _commit_result

    created = await _create_stack(
        target_url=stack["target_url"], gde_url=stack["gde_url"]
    )
    execution_id = await _execute(stack, created)
    try:
        async def fail_save(*_args: Any, **_kwargs: Any) -> Any:
            raise TraceStorageError("disk full")

        monkeypatch.setattr(trace_store, "save_execution_trace", fail_save)
        async with SessionLocal() as db:
            record = await db.get(ExecutionRecord, execution_id)
            assert record is not None
            reclaim_count = int(record.reclaim_count or 0)
            status = str(record.telemetry_status)
            project_id = int(record.project_id)
            project_row = await db.get(Project, project_id)
            domain_id = int(project_row.domain_id) if project_row else None
            stage = record.project_stage
            trace_ref = record.trace_blob_ref
        assert trace_ref
        committed = await _commit_result(
            execution_id=execution_id,
            project_id=project_id,
            stage=stage,
            domain_id=domain_id,
            expected_reclaim_count=reclaim_count,
            expected_status=status,
            expected_attempts=0,
            result=TelemetryCollectResult.complete([]),
            provider_id=created["provider_id"],
            trace_ref=trace_ref,
        )
        assert committed is True
        async with SessionLocal() as db:
            refreshed = await db.get(ExecutionRecord, execution_id)
            assert refreshed is not None
            assert refreshed.telemetry_status == "PENDING"
            assert refreshed.telemetry_next_retry_at is not None
    finally:
        await _cleanup_stack(created, execution_id)


# ---------------------------------------------------------------------- #
# 15) 1M 终审阻断项 P1-02 / P1-03 / P2-01 / P2-15 回归
# ---------------------------------------------------------------------- #
async def test_inline_debug_team_prefix_backfill_and_scheduler_hydrate(stack) -> None:
    """P1-02 & P2-03：内联执行带团队前缀 trace 时写入 project_stage 且阶段 B 可正确 hydrate 与回填。"""
    from billing_qa.core.context import project_context
    from billing_qa.models.workspace import AgentDomain
    from billing_qa.services.telemetry.scheduler import _candidates, _load_snapshot

    created = await _create_stack(
        target_url=stack["target_url"], gde_url=stack["gde_url"]
    )
    async with open_bypass_session() as db:
        env = await db.get(Environment, created["env_id"])
        assert env is not None
        project_id = int(env.project_id)
        proj = await db.get(Project, project_id)
        assert proj is not None
        dom = await db.get(AgentDomain, int(proj.domain_id))
        assert dom is not None
        domain_id = int(dom.id)
        domain_code = str(dom.code)
        stage = str(proj.stage)

    snapshot = {
        "case_type": "SINGLE",
        "query": "本月账单是多少",
        "environment_id": created["env_id"],
        "request_variables": {"userid": "u_alice"},
        "grading_mode": "LEGACY",
    }
    stack["gde"].fail_detail_calls = 0
    with project_context(
        project_id,
        stage=stage,
        domain_id=domain_id,
        domain_code=domain_code,
    ):
        execution_id = await CaseExecutor().execute(
            case_id=created["case_id"],
            case_version=created["version"],
            snapshot=snapshot,
            source="DEBUG",
        )
    try:
        async with open_bypass_session() as db:
            rec = await db.get(ExecutionRecord, execution_id)
            assert rec is not None
            assert rec.project_stage == stage
            assert rec.trace_blob_ref and rec.trace_blob_ref.startswith(
                f"{domain_code}/{stage.lower()}/"
            )
            # 模拟历史遗留 project_stage=None 行，验证阶段 B 仍可通过 Project.stage 兜底成功回填与 hydrate
            rec.project_stage = None
            rec.telemetry_next_retry_at = now()
            await db.commit()

        candidates = await _candidates(50)
        cand = next(item for item in candidates if item["execution_id"] == execution_id)
        snap = await _load_snapshot(
            execution_id,
            project_id,
            cand["stage"],
            cand["domain_id"],
            domain_code=cand["domain_code"],
        )
        assert snap is not None
        assert snap["record"].trace_expired is False
        assert snap["turns"][0].request_payload is not None

        for _ in range(4):
            await asyncio.sleep(0.01)
            await run_telemetry_backfill()
            async with open_bypass_session() as db:
                rec = await db.get(ExecutionRecord, execution_id)
                if rec is not None and rec.telemetry_status == "ENRICHED":
                    break
        async with open_bypass_session() as db:
            rec = await db.get(ExecutionRecord, execution_id)
            assert rec is not None and rec.telemetry_status == "ENRICHED"
    finally:
        await _cleanup_stack(created, execution_id)


async def test_stage_a_and_b_redact_runtime_token_and_sensitive_keys(stack) -> None:
    """P1-03 & P2-04 & P2-05：pre_hook 运行期 Token/Cookie 与 binding/raw_payload 敏感键绝不明文落盘。"""
    runtime_token = "RUNTIME-AUTH-TOK-SECRET-7788"
    bridge_cookie = "RUNTIME-COOKIE-SECRET-9900"
    binding_secret = "BINDING-SECRET-XYZ-1122"
    stack["target"].routes["/login"] = lambda _p, _s: (
        200,
        {"data": {"token": runtime_token}},
    )
    stack["target"].routes["/chat"] = lambda p, _s: (
        200,
        {"answer": "ok", "session_id": "s-sec"},
    )
    stack["gde"].routes["/api/session/list"] = lambda _p, _s: (
        200,
        {
            "data": {
                "items": [
                    {
                        "userQuery": "本月账单是多少",
                        "echoToken": runtime_token,
                        "echoCookie": bridge_cookie,
                        "headers": {"Authorization": f"Bearer {runtime_token}"},
                        "steps": [
                            {
                                "id": "n1",
                                "kind": "TOOL",
                                "name": "auth",
                                "input": {"token": "INTERNAL-NODE-SECRET", "echo": runtime_token},
                                "output": {"cookie": bridge_cookie},
                            }
                        ],
                    }
                ]
            }
        },
    )
    created = await _create_stack(
        target_url=stack["target_url"],
        gde_url=stack["gde_url"],
        async_enabled=False,
    )
    async with open_bypass_session() as db:
        env = await db.get(Environment, created["env_id"])
        assert env is not None
        env.pre_hooks = [
            {
                "step_id": "login",
                "enabled": True,
                "method": "POST",
                "path": "/login",
                "body": {},
                "extract": {"auth_token": {"source": "body", "expr": "$.data.token"}},
                "cookies": {"GW_SID": bridge_cookie},
            }
        ]
        env.telemetry_binding = {"agent_code": "bill", "api_key": binding_secret}
        await db.commit()

    execution_id = await _execute(stack, created)
    try:
        async with open_bypass_session() as db:
            rec = (
                await db.execute(
                    select(ExecutionRecord)
                    .where(ExecutionRecord.id == execution_id)
                    .options(selectinload(ExecutionRecord.turns))
                )
            ).scalar_one()
            await hydrate_execution_detail(db, rec)
            dumped = json.dumps(
                {
                    "telemetry": rec.telemetry,
                    "tracks": rec.turns[0].telemetry_tracks,
                },
                ensure_ascii=False,
            )
            assert runtime_token not in dumped
            assert bridge_cookie not in dumped
            assert binding_secret not in dumped
            assert "INTERNAL-NODE-SECRET" not in dumped
            assert "bill" in dumped
    finally:
        await _cleanup_stack(created, execution_id)


async def test_sync_only_generic_http_completes_and_invalid_plugin_fails(
    monkeypatch, stack
) -> None:
    """P2-01 & P2-15：仅配同步步骤的底座直接 ENRICHED；非法插件返回类型直接 FAILED 不死循环。"""
    created = await _create_stack(
        target_url=stack["target_url"], gde_url=stack["gde_url"]
    )
    async with open_bypass_session() as db:
        prov = await db.get(TelemetryProvider, created["provider_id"])
        env = await db.get(Environment, created["env_id"])
        assert prov is not None and env is not None
        cfg = dict(prov.collector_config or {})
        cfg["async_detail_pipeline"] = {"enabled": False}
        prov.collector_config = cfg
        env.telemetry_binding = {"agent_code": "bill-sync-only"}
        await db.commit()

    execution_id = await _execute(stack, created)
    try:
        async with SessionLocal() as db:
            rec = await db.get(ExecutionRecord, execution_id)
            assert rec is not None
            assert rec.telemetry_status == "ENRICHED"

        # 模拟非法插件返回 None → P2-15 必须直接落 FAILED
        async def bad_collect(*_args: Any, **_kwargs: Any) -> Any:
            return None

        monkeypatch.setattr(telemetry_runner, "collect_turns_async", bad_collect)
        async with SessionLocal() as db:
            rec = await db.get(ExecutionRecord, execution_id)
            assert rec is not None
            rec.telemetry_status = "PENDING"
            rec.telemetry_attempts = 0
            rec.telemetry_next_retry_at = now()
            await db.commit()
        async with open_bypass_session() as db:
            prov = await db.get(TelemetryProvider, created["provider_id"])
            assert prov is not None
            prov.provider_type = "CUSTOM_BAD_RET"
            await db.commit()
        await run_telemetry_backfill()
        async with SessionLocal() as db:
            rec = await db.get(ExecutionRecord, execution_id)
            assert rec is not None
            assert rec.telemetry_status == "FAILED"
    finally:
        await _cleanup_stack(created, execution_id)


# ---------------------------------------------------------------------- #
# P1-04 / P1-05：运行期逐轮、失败路径与阶段 B 真实异步脱敏
# ---------------------------------------------------------------------- #
def _event_payloads(queue: asyncio.Queue[dict[str, Any]]) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    while True:
        try:
            events.append(queue.get_nowait())
        except asyncio.QueueEmpty:
            return events


async def test_runtime_token_and_jar_cookie_redacted_in_turn_pg_sse_and_cold_trace(
    stack,
) -> None:
    """P1-04 & P2-16：逐轮回答回显 pre_hook Token + Jar-only Cookie 时全链路脱敏。"""
    from billing_qa.core.event_bus import event_bus

    runtime_token = "RUNTIME-PERTURN-TOK-4242"
    jar_cookie = "JAR-ONLY-COOKIE-SECRET-9911"
    stack["target"].routes["/login"] = lambda _p, _s: (
        200,
        {"data": {"token": runtime_token}},
        {"Set-Cookie": f"JAR_ONLY={jar_cookie}; Path=/; HttpOnly"},
    )
    stack["target"].routes["/chat"] = lambda _p, _s: (
        200,
        {
            "answer": f"your token is {runtime_token}, cookie is {jar_cookie}",
            "sessionId": "s-per-turn",
        },
    )
    created = await _create_stack(
        target_url=stack["target_url"],
        gde_url=stack["gde_url"],
        async_enabled=False,
    )
    async with open_bypass_session() as db:
        env = await db.get(Environment, created["env_id"])
        assert env is not None
        env.pre_hooks = [
            {
                "step_id": "login",
                "enabled": True,
                "method": "POST",
                "path": "/login",
                "body": {},
                "extract": {
                    "auth_token": {"source": "body", "expr": "$.data.token"}
                },
                # 关闭跨主机桥接：登录 Cookie 只进入本执行 Jar（P2-16）
                "forward_cookies_across_hosts": False,
            }
        ]
        await db.commit()

    queues: list[asyncio.Queue[dict[str, Any]]] = []

    async def on_started(execution_id: int) -> None:
        queues.append(await event_bus.subscribe_execution(execution_id))

    execution_id = await CaseExecutor().execute(
        case_id=created["case_id"],
        case_version=created["version"],
        snapshot={
            "case_type": "SINGLE",
            "query": "本月账单是多少",
            "environment_id": created["env_id"],
            "grading_mode": "LEGACY",
        },
        source="DEBUG",
        on_started=on_started,
    )
    try:
        events = [payload for queue in queues for payload in _event_payloads(queue)]
        turn_events = [event for event in events if event.get("type") == "turn"]
        assert turn_events
        turn_dump = json.dumps(turn_events, ensure_ascii=False)
        assert runtime_token not in turn_dump
        assert jar_cookie not in turn_dump

        async with open_bypass_session() as db:
            rec = (
                await db.execute(
                    select(ExecutionRecord)
                    .where(ExecutionRecord.id == execution_id)
                    .options(selectinload(ExecutionRecord.turns))
                )
            ).scalar_one()
            assert rec.trace_blob_ref
            assert runtime_token not in (rec.turns[0].final_answer or "")
            assert jar_cookie not in (rec.turns[0].final_answer or "")
            raw_trace = await trace_store.read_execution_trace(
                project_id=int(rec.project_id), ref=rec.trace_blob_ref
            )
        cold_dump = json.dumps(raw_trace, ensure_ascii=False)
        assert runtime_token not in cold_dump
        assert jar_cookie not in cold_dump
    finally:
        for queue in queues:
            await event_bus.unsubscribe_execution(execution_id, queue)
        await _cleanup_stack(created, execution_id)


async def test_runtime_401_echo_redacted_in_error_message_and_status_sse(stack) -> None:
    """P1-04：目标第 1 轮 401 且错误体回显运行期 Token/Cookie 时 PG 与 status SSE 均脱敏。"""
    from billing_qa.core.event_bus import event_bus

    runtime_token = "RUNTIME-ERRPATH-TOK-9999"
    jar_cookie = "JAR-ONLY-ERR-COOKIE-7777"
    stack["target"].routes["/login"] = lambda _p, _s: (
        200,
        {"data": {"token": runtime_token}},
        {"Set-Cookie": f"JAR_ONLY={jar_cookie}; Path=/; HttpOnly"},
    )
    stack["target"].routes["/chat"] = lambda _p, _s: (
        401,
        {"error": f"unauthorized echo={runtime_token}; cookie={jar_cookie}"},
    )
    created = await _create_stack(
        target_url=stack["target_url"],
        gde_url=stack["gde_url"],
        async_enabled=False,
    )
    async with open_bypass_session() as db:
        env = await db.get(Environment, created["env_id"])
        assert env is not None
        env.pre_hooks = [
            {
                "step_id": "login",
                "enabled": True,
                "method": "POST",
                "path": "/login",
                "body": {},
                "extract": {
                    "auth_token": {"source": "body", "expr": "$.data.token"}
                },
                "forward_cookies_across_hosts": False,
            }
        ]
        await db.commit()

    queues: list[asyncio.Queue[dict[str, Any]]] = []

    async def on_started(execution_id: int) -> None:
        queues.append(await event_bus.subscribe_execution(execution_id))

    execution_id = await CaseExecutor().execute(
        case_id=created["case_id"],
        case_version=created["version"],
        snapshot={
            "case_type": "SINGLE",
            "query": "本月账单是多少",
            "environment_id": created["env_id"],
            "grading_mode": "LEGACY",
        },
        source="DEBUG",
        on_started=on_started,
    )
    try:
        events = [payload for queue in queues for payload in _event_payloads(queue)]
        status_events = [event for event in events if event.get("type") == "status"]
        assert status_events
        status_dump = json.dumps(status_events, ensure_ascii=False)
        assert runtime_token not in status_dump
        assert jar_cookie not in status_dump

        async with open_bypass_session() as db:
            rec = await db.get(ExecutionRecord, execution_id)
            assert rec is not None
            assert rec.status == "ERROR"
            assert runtime_token not in (rec.error_message or "")
            assert jar_cookie not in (rec.error_message or "")
    finally:
        for queue in queues:
            await event_bus.unsubscribe_execution(execution_id, queue)
        await _cleanup_stack(created, execution_id)


async def test_stage_b_async_backfill_redacts_dynamic_token_jar_cookie_and_env_secret(
    stack,
) -> None:
    """P1-05：async_enabled=True + 真实 run_telemetry_backfill 覆盖阶段 B 值脱敏。"""
    from billing_qa.core.crypto import encrypt_value
    from billing_qa.models.environment import EnvironmentVariable

    runtime_token = "RUNTIME-STAGE-B-TOKEN-5151"
    jar_cookie = "JAR-ONLY-STAGE-B-COOKIE-6161"
    env_secret = "ENV-SECRET-STAGE-B-7171"
    stack["target"].routes["/login"] = lambda _p, _s: (
        200,
        {"data": {"token": runtime_token}},
        {"Set-Cookie": f"JAR_ONLY={jar_cookie}; Path=/; HttpOnly"},
    )
    stack["target"].routes["/chat"] = lambda _p, _s: (
        200,
        {"answer": "ok", "sessionId": "s-stage-b"},
    )

    detail_payload = {
        "data": {
            "reasoningContent": f"thinking {runtime_token} / {jar_cookie} / {env_secret}",
            "echo": runtime_token,
            "spans": [
                {
                    "id": "auth",
                    "kind": "TOOL",
                    "name": "auth",
                    "status": "OK",
                    "input": {"auth": runtime_token},
                    "output": {"echo": jar_cookie},
                    "attributes": {"jwt": env_secret},
                },
                {
                    "id": "sql",
                    "kind": "SQL",
                    "name": "bill_sql",
                    "status": "OK",
                    "input": {"query": "SELECT amount FROM bill"},
                    "output": {"columns": ["amount"], "rows": [[100]]},
                },
            ],
            "dbExecutions": [
                {
                    "engine": "SQL",
                    "toolName": "query_bill",
                    "script": "SELECT amount FROM bill WHERE id = 1",
                    "params": {"id": 1, "echo": runtime_token},
                    "status": "SUCCESS",
                    "costMs": 12,
                    "result": {"columns": ["amount"], "rows": [[100]]},
                }
            ],
        }
    }
    stack["gde"].routes["/api/trace/query-list"] = lambda _p, _s: (
        200,
        {
            "data": {
                "records": [
                    {"traceId": "trace-sec", "userQuery": "本月账单是多少"}
                ]
            }
        },
    )
    stack["gde"].routes["/api/trace/detail"] = lambda _p, _s: (200, detail_payload)

    created = await _create_stack(
        target_url=stack["target_url"],
        gde_url=stack["gde_url"],
        async_enabled=True,
    )
    async with open_bypass_session() as db:
        env = await db.get(Environment, created["env_id"])
        assert env is not None
        env.pre_hooks = [
            {
                "step_id": "login",
                "enabled": True,
                "method": "POST",
                "path": "/login",
                "body": {},
                "extract": {
                    "auth_token": {"source": "body", "expr": "$.data.token"}
                },
                "forward_cookies_across_hosts": False,
            }
        ]
        db.add(
            EnvironmentVariable(
                project_id=env.project_id,
                environment_id=env.id,
                key="ENV_SECRET",
                value_encrypted=encrypt_value(env_secret),
                is_secret=True,
            )
        )
        await db.commit()

    execution_id = await _execute(stack, created)
    try:
        await run_telemetry_backfill()
        async with open_bypass_session() as db:
            rec = (
                await db.execute(
                    select(ExecutionRecord)
                    .where(ExecutionRecord.id == execution_id)
                    .options(selectinload(ExecutionRecord.turns))
                )
            ).scalar_one()
            assert rec.telemetry_status == "ENRICHED"
            assert rec.trace_blob_ref
            raw_trace = await trace_store.read_execution_trace(
                project_id=int(rec.project_id), ref=rec.trace_blob_ref
            )
            assert raw_trace is not None
            cold_dump = json.dumps(raw_trace, ensure_ascii=False)
            assert runtime_token not in cold_dump
            assert jar_cookie not in cold_dump
            assert env_secret not in cold_dump
            detail_track = raw_trace["turns"]["1"]["telemetry_tracks"]["detail_async"]
            assert detail_track["model_thinking"] != (
                f"thinking {runtime_token} / {jar_cookie} / {env_secret}"
            )
            assert "SELECT amount FROM bill WHERE id = 1" in cold_dump
            assert "amount" in cold_dump

            await hydrate_execution_detail(db, rec)
            hydrated_dump = json.dumps(
                {"telemetry": rec.telemetry, "tracks": rec.turns[0].telemetry_tracks},
                ensure_ascii=False,
            )
            assert runtime_token not in hydrated_dump
            assert jar_cookie not in hydrated_dump
            assert env_secret not in hydrated_dump
            assert "SELECT amount FROM bill WHERE id = 1" in hydrated_dump

            # 阶段 B 收敛后旁路密钥文件必须删除
            assert (
                await trace_store.read_execution_secrets(
                    project_id=int(rec.project_id), ref=rec.trace_blob_ref
                )
                == set()
            )
    finally:
        await _cleanup_stack(created, execution_id)


async def test_generic_http_async_hard_gate_converges_enriched_even_if_binding_requests_async(
    monkeypatch, stack
) -> None:
    """P2-20：底座关闭 async_detail_pipeline 时，环境 async_enabled=True 不得强行异步。"""
    created = await _create_stack(
        target_url=stack["target_url"], gde_url=stack["gde_url"]
    )
    async with open_bypass_session() as db:
        prov = await db.get(TelemetryProvider, created["provider_id"])
        env = await db.get(Environment, created["env_id"])
        assert prov is not None and env is not None
        cfg = dict(prov.collector_config or {})
        cfg["async_detail_pipeline"] = {"enabled": False}
        prov.collector_config = cfg
        env.telemetry_binding = {
            "agent_code": "bill-hard-gate",
            "sync_enabled": True,
            "async_enabled": True,
        }
        await db.commit()

    async def _must_not_run(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("底座关闭异步管线时不得调用 collect_turns_async")

    monkeypatch.setattr(telemetry_runner, "collect_turns_async", _must_not_run)
    execution_id = await _execute(stack, created)
    try:
        async with open_bypass_session() as db:
            rec = await db.get(ExecutionRecord, execution_id)
            assert rec is not None
            if rec.telemetry_status in {"PENDING", "PARTIAL"}:
                rec.telemetry_next_retry_at = now()
                await db.commit()
        await run_telemetry_backfill()
        async with open_bypass_session() as db:
            rec = await db.get(ExecutionRecord, execution_id)
            assert rec is not None
            assert rec.telemetry_status == "ENRICHED"
    finally:
        await _cleanup_stack(created, execution_id)


async def test_record_missing_case_error_writes_project_stage() -> None:
    """P2-19：用例已删除的终态 ERROR 记录同样写入 project_stage。"""
    from billing_qa.core.context import project_context
    from billing_qa.services.engine.scheduler import BatchScheduler

    async with open_bypass_session() as db:
        project = (
            await db.execute(select(Project).where(Project.code == "ask-bill-dev"))
        ).scalar_one()
        project_id = int(project.id)
        stage = str(project.stage)
        domain_id = project.domain_id
        missing_case = CaseModel(
            project_id=project_id,
            code=f"MISSING-{uuid.uuid4().hex[:8]}",
            name="已删除用例占位",
            case_type="SINGLE",
            status="ACTIVE",
            query="q",
            current_version=1,
        )
        db.add(missing_case)
        await db.flush()
        missing_case_id = int(missing_case.id)
        await db.commit()
    execution_id: int | None = None
    try:
        with project_context(project_id, stage=stage, domain_id=domain_id):
            execution_id = await BatchScheduler._record_missing_case_error(
                task_id=None,  # type: ignore[arg-type]
                case_id=missing_case_id,
                environment_id=None,
                source="DEBUG",  # type: ignore[arg-type]
                attempt_no=1,
            )
        async with open_bypass_session() as db:
            rec = await db.get(ExecutionRecord, execution_id)
            assert rec is not None
            assert rec.project_stage == stage
    finally:
        async with open_bypass_session() as db:
            if execution_id is not None:
                await db.execute(
                    delete(ExecutionRecord).where(ExecutionRecord.id == execution_id)
                )
            await db.execute(
                delete(CaseModel).where(CaseModel.id == missing_case_id)
            )
            await db.commit()

# ---------------------------------------------------------------------- #
# P1-04 / P1-06 终审阻断项：裁判/自检收口与静态模板字面量端到端脱敏
# ---------------------------------------------------------------------- #
async def _api_detail_and_raw(project_id: int, execution_id: int) -> tuple[Any, Any]:
    """通过真实 ASGI API 读取执行详情与 /raw（管理员 + 项目头）。"""
    from billing_qa.main import app

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://t/api/v1", timeout=30
    ) as client:
        login = await client.post(
            "/auth/login", json={"username": "admin", "password": "admin123"}
        )
        assert login.status_code == 200, login.text
        headers = {
            "Authorization": f"Bearer {login.json()['access_token']}",
            "X-Project-Id": str(project_id),
        }
        detail = await client.get(f"/executions/{execution_id}", headers=headers)
        raw = await client.get(f"/executions/{execution_id}/raw", headers=headers)
    return detail, raw


async def test_p1_04_judge_and_self_check_redacted_before_persist_and_api(
    monkeypatch, stack
) -> None:
    """P1-04：真实裁判 + 自检回显运行期 Token/静态模板 Secret，全字段落库与 API 零明文。"""
    import billing_qa.services.engine.judge as judge_module

    runtime_token = "RUNTIME-JUDGE-SELFCHECK-TOK-7788"
    header_secret = "HEADER-STATIC-JUDGE-SECRET-9191"
    cookie_secret = "COOKIE-STATIC-JUDGE-SECRET-8181"
    self_check_echo = "SELF-CHECK-CONCLUSION-ECHO-3131"

    stack["target"].routes["/login"] = lambda _p, _s: (
        200,
        {"data": {"token": runtime_token}},
    )

    def chat(payload: dict[str, Any], app: MockApp) -> tuple[int, dict[str, Any]]:
        count = app.calls.get("/chat", 0)
        if count <= 1:
            answer = (
                f"answer includes {runtime_token} / {header_secret} / {cookie_secret}"
            )
        else:
            answer = (
                "self-check conclusion echoes "
                f"{runtime_token} / {header_secret} / {cookie_secret} / {self_check_echo}"
            )
        return 200, {"answer": answer, "sessionId": "s-judge"}

    stack["target"].routes["/chat"] = chat
    created = await _create_stack(
        target_url=stack["target_url"],
        gde_url=stack["gde_url"],
        async_enabled=False,
    )
    async with open_bypass_session() as db:
        env = await db.get(Environment, created["env_id"])
        assert env is not None
        env.headers_template = {
            "Authorization": f"Bearer {header_secret}",
            "Content-Type": "application/json",
        }
        env.cookies_template = {"sid": cookie_secret}
        env.pre_hooks = [
            {
                "step_id": "login",
                "enabled": True,
                "method": "POST",
                "path": "/login",
                "body": {},
                "extract": {"auth_token": {"source": "body", "expr": "$.data.token"}},
                "forward_cookies_across_hosts": False,
            }
        ]
        await db.commit()

    captured_prompts: list[str] = []

    class _EchoJudgeClient:
        def __init__(self, model: Any) -> None:
            self.model = model

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *exc_info: object) -> None:
            return None

        async def chat(self, messages: list[dict[str, str]], **_kwargs: Any) -> Any:
            prompt = "\n".join(str(item.get("content") or "") for item in messages)
            captured_prompts.append(prompt)
            payload = {
                "pass": False,
                "total_score": 0,
                "dimension_scores": {
                    "data_accuracy": 0,
                    "logic_consistency": 0,
                    "goal_completion": 0,
                    "tone_clarity": 0,
                },
                "error_tags": ["数据错误"],
                # 故意回显目标回答中的凭据，证明确实由收口/结果脱敏兜底
                "reason": (
                    "裁判引用目标回答："
                    f"{runtime_token} / {header_secret} / {cookie_secret}"
                ),
            }
            return SimpleNamespace(
                content=json.dumps(payload, ensure_ascii=False),
                prompt_tokens=11,
                completion_tokens=7,
                latency_ms=1.0,
            )

    monkeypatch.setattr(judge_module, "LLMClient", _EchoJudgeClient)
    monkeypatch.setattr(CaseExecutor, "_complete", _REAL_COMPLETE)

    async def fake_load(db, snapshot, default_environment_id=None):
        env_id = default_environment_id or snapshot.get("environment_id")
        env = (
            await db.execute(
                select(Environment)
                .options(selectinload(Environment.variables))
                .where(Environment.id == env_id)
            )
        ).scalar_one()
        from billing_qa.services.adapter.target_api import EnvContext

        return ExecutionContext(
            env=EnvContext.from_orm(env),
            simulator_model=None,
            judge_models=[
                SimpleNamespace(id=None, name="judge-echo", model_name="mock/judge")
            ],
            simulator_prompt="",
            simulator_prompt_version=None,
            judge_prompt=(
                "评估对话：\n{{chat_history}}\n预期：{{expected_answer}}\n只输出 JSON"
            ),
            judge_prompt_version=1,
            judge_strategy="AVG",
            pass_threshold=60.0,
            self_check_prompt=(
                "请自检：\n{{final_answer}}\n裁判理由：{{judge_reasons}}\n说明原因"
            ),
            self_check_template_code="SELF_CHECK_DEFAULT",
        )

    monkeypatch.setattr(
        "billing_qa.services.engine.executor.load_execution_context", fake_load
    )

    execution_id = await CaseExecutor().execute(
        case_id=created["case_id"],
        case_version=created["version"],
        snapshot={
            "case_type": "SINGLE",
            "query": "本月账单是多少",
            "environment_id": created["env_id"],
            "grading_mode": "LEGACY",
        },
        source="DEBUG",
        enable_self_check=True,
    )
    try:
        assert captured_prompts, "裁判模型必须被真实调用"
        prompt_dump = "\n".join(captured_prompts)
        for secret in (runtime_token, header_secret, cookie_secret):
            assert secret not in prompt_dump, "裁判 Prompt 源头仍泄漏"

        async with open_bypass_session() as db:
            rec = (
                await db.execute(
                    select(ExecutionRecord)
                    .where(ExecutionRecord.id == execution_id)
                    .options(
                        selectinload(ExecutionRecord.turns),
                        selectinload(ExecutionRecord.judges),
                    )
                )
            ).scalar_one()
            assert rec.self_check and rec.self_check.get("status") == "DONE"
            assert rec.judges
            for secret in (runtime_token, header_secret, cookie_secret):
                assert secret not in json.dumps(
                    rec.judge_result, ensure_ascii=False
                )
                assert secret not in json.dumps(rec.self_check, ensure_ascii=False)
                for judge in rec.judges:
                    assert secret not in (judge.judge_prompt or "")
                    assert secret not in (judge.reason or "")
                    assert secret not in json.dumps(
                        judge.raw_response, ensure_ascii=False
                    )
                assert secret not in (rec.turns[0].final_answer or "")
            self_check = rec.self_check
            for field in ("prompt", "conclusion", "request_payload", "response_raw"):
                assert secret not in json.dumps(
                    self_check.get(field), ensure_ascii=False
                )
            assert "self-check conclusion echoes" in self_check["conclusion"]
            raw_trace = await trace_store.read_execution_trace(
                project_id=int(rec.project_id), ref=rec.trace_blob_ref
            )
        cold_dump = json.dumps(raw_trace, ensure_ascii=False)
        for secret in (runtime_token, header_secret, cookie_secret):
            assert secret not in cold_dump

        detail, raw = await _api_detail_and_raw(int(rec.project_id), execution_id)
        assert detail.status_code == 200, detail.text
        assert raw.status_code == 200, raw.text
        for secret in (runtime_token, header_secret, cookie_secret):
            assert secret not in detail.text
            assert secret not in raw.text
        detail_json = detail.json()
        assert detail_json["self_check"]["conclusion"]
        assert detail_json["judges"][0]["judge_prompt"]
        assert raw.json()["judges"][0]["prompt"]
        assert "answer includes" in json.dumps(
            raw.json()["turns"], ensure_ascii=False
        )
    finally:
        await _cleanup_stack(created, execution_id)


async def test_p1_06_static_template_and_auth_literals_redacted_end_to_end(
    stack,
) -> None:
    """P1-06：headers/cookies/pre_hooks/basic/mTLS 静态字面量回显在 Trace/错误/API 零明文。"""
    from billing_qa.core.crypto import encrypt_value
    from billing_qa.core.event_bus import event_bus

    header_secret = "HEADER-STATIC-LITERAL-9191"
    cookie_secret = "COOKIE-STATIC-LITERAL-8181"
    hook_cookie = "HOOK-COOKIE-STATIC-7171"
    basic_pass = "BASIC-AUTH-PASS-6161"
    mtls_pass = "MTLS-KEY-PASS-5151"
    echo_text = (
        f"hdr={header_secret} cookie={cookie_secret} hook={hook_cookie} "
        f"basic={basic_pass} mtls={mtls_pass}"
    )

    stack["target"].routes["/chat"] = lambda _p, _s: (
        200,
        {"answer": f"回显静态凭据：{echo_text}", "sessionId": "s-static"},
    )
    created = await _create_stack(
        target_url=stack["target_url"],
        gde_url=stack["gde_url"],
        async_enabled=False,
    )
    async with open_bypass_session() as db:
        env = await db.get(Environment, created["env_id"])
        assert env is not None
        env.headers_template = {
            "Authorization": f"Bearer {header_secret}",
            "Content-Type": "application/json",
        }
        env.cookies_template = {"sid": cookie_secret}
        env.pre_hooks = [
            {
                "step_id": "disabled-hook",
                "enabled": False,
                "method": "POST",
                "path": "/login",
                "cookies": {"hook_sid": hook_cookie},
            }
        ]
        env.basic_auth = {
            "username": "u_static",
            "password_encrypted": encrypt_value(basic_pass),
        }
        env.mtls = {"key_password_encrypted": encrypt_value(mtls_pass)}
        await db.commit()

    async with open_bypass_session() as db:
        env = await db.get(Environment, created["env_id"])
        from billing_qa.services.adapter.target_api import EnvContext

        runtime_secret_values = EnvContext.from_orm(env).secret_values  # type: ignore[arg-type]
        for secret in (header_secret, cookie_secret, hook_cookie, basic_pass, mtls_pass):
            assert secret in runtime_secret_values, f"静态字面量未进入执行脱敏集合: {secret}"

    queues: list[asyncio.Queue[dict[str, Any]]] = []

    async def on_started(execution_id: int) -> None:
        queues.append(await event_bus.subscribe_execution(execution_id))

    execution_ids: list[int] = []
    try:
        success_id = await CaseExecutor().execute(
            case_id=created["case_id"],
            case_version=created["version"],
            snapshot={
                "case_type": "SINGLE",
                "query": "本月账单是多少",
                "environment_id": created["env_id"],
                "grading_mode": "LEGACY",
            },
            source="DEBUG",
            on_started=on_started,
        )
        execution_ids.append(success_id)

        async with open_bypass_session() as db:
            rec = (
                await db.execute(
                    select(ExecutionRecord)
                    .where(ExecutionRecord.id == success_id)
                    .options(selectinload(ExecutionRecord.turns))
                )
            ).scalar_one()
            answer = rec.turns[0].final_answer or ""
            for secret in (header_secret, cookie_secret, hook_cookie, basic_pass, mtls_pass):
                assert secret not in answer
            assert "回显静态凭据" in answer
            raw_trace = await trace_store.read_execution_trace(
                project_id=int(rec.project_id), ref=rec.trace_blob_ref
            )
        cold_dump = json.dumps(raw_trace, ensure_ascii=False)
        for secret in (header_secret, cookie_secret, hook_cookie, basic_pass, mtls_pass):
            assert secret not in cold_dump

        detail, raw = await _api_detail_and_raw(int(rec.project_id), success_id)
        assert detail.status_code == 200, detail.text
        assert raw.status_code == 200, raw.text
        for secret in (header_secret, cookie_secret, hook_cookie, basic_pass, mtls_pass):
            assert secret not in detail.text
            assert secret not in raw.text

        # 401 错误体回显同样必须脱敏（PG error_message + status SSE）。
        stack["target"].routes["/chat"] = lambda _p, _s: (
            401,
            {"error": f"unauthorized echo={echo_text}"},
        )
        failed_id = await CaseExecutor().execute(
            case_id=created["case_id"],
            case_version=created["version"],
            snapshot={
                "case_type": "SINGLE",
                "query": "本月账单是多少",
                "environment_id": created["env_id"],
                "grading_mode": "LEGACY",
            },
            source="DEBUG",
            on_started=on_started,
        )
        execution_ids.append(failed_id)
        async with open_bypass_session() as db:
            failed = await db.get(ExecutionRecord, failed_id)
            assert failed is not None
            assert failed.status == "ERROR"
            for secret in (
                header_secret,
                cookie_secret,
                hook_cookie,
                basic_pass,
                mtls_pass,
            ):
                assert secret not in (failed.error_message or "")

        events = [payload for queue in queues for payload in _event_payloads(queue)]
        status_events = [event for event in events if event.get("type") == "status"]
        assert status_events
        status_dump = json.dumps(status_events, ensure_ascii=False)
        for secret in (header_secret, cookie_secret, hook_cookie, basic_pass, mtls_pass):
            assert secret not in status_dump

        turn_events = [event for event in events if event.get("type") == "turn"]
        assert turn_events
        turn_dump = json.dumps(turn_events, ensure_ascii=False)
        for secret in (header_secret, cookie_secret, hook_cookie, basic_pass, mtls_pass):
            assert secret not in turn_dump
    finally:
        import contextlib

        for queue in queues:
            for execution_id in execution_ids:
                with contextlib.suppress(Exception):
                    await event_bus.unsubscribe_execution(execution_id, queue)
        for execution_id in execution_ids:
            await _cleanup_stack(created, execution_id)


# ---------------------------------------------------------------------- #
# 第 6 轮终审 P1-04 残余：ANSWER_CONTRACT FactResult 子表 / 语义 Prompt 脱敏
# ---------------------------------------------------------------------- #
async def test_p1_04_answer_contract_fact_result_subtable_redacted(
    monkeypatch, stack
) -> None:
    """真实 ANSWER_CONTRACT 执行：PG fact_result 子表全字段零明文。"""
    runtime_token = "RUNTIME-CONTRACT-TOK-R6-778899"
    header_secret = "HEADER-CONTRACT-SECRET-R6-9191"
    cookie_secret = "COOKIE-CONTRACT-SECRET-R6-8181"

    stack["target"].routes["/login"] = lambda _p, _s: (
        200,
        {"data": {"token": runtime_token}},
    )
    stack["target"].routes["/chat"] = lambda _p, _s: (
        200,
        {
            "answer": (
                f"账单 100 元 {runtime_token} {header_secret} {cookie_secret}"
            ),
            "sessionId": "s-contract-fact",
        },
    )
    created = await _create_stack(
        target_url=stack["target_url"],
        gde_url=stack["gde_url"],
        async_enabled=False,
    )
    async with open_bypass_session() as db:
        env = await db.get(Environment, created["env_id"])
        assert env is not None
        env.headers_template = {
            "Authorization": f"Bearer {header_secret}",
            "Content-Type": "application/json",
        }
        env.cookies_template = {"sid": cookie_secret}
        env.pre_hooks = [
            {
                "step_id": "login",
                "enabled": True,
                "method": "POST",
                "path": "/login",
                "body": {},
                "extract": {"auth_token": {"source": "body", "expr": "$.data.token"}},
                "forward_cookies_across_hosts": False,
            }
        ]
        await db.commit()

    # stack 夹具默认 patch 掉 _complete（LEGACY 快路径），此处还原真实契约判分。
    monkeypatch.setattr(CaseExecutor, "_complete", _REAL_COMPLETE)

    execution_id = await CaseExecutor().execute(
        case_id=created["case_id"],
        case_version=created["version"],
        snapshot={
            "case_type": "SINGLE",
            "query": "本月账单是多少",
            "environment_id": created["env_id"],
            "grading_mode": "ANSWER_CONTRACT",
            "as_of": "2026-12",
            "answer_envelope": {
                "must": [
                    {
                        "id": "amount",
                        "label": "账单",
                        "kind": "scalar",
                        "value": 100,
                        "unit": "CNY",
                    }
                ],
                "must_not": [],
                "extras_policy": "lenient",
            },
        },
        source="DEBUG",
    )
    try:
        async with open_bypass_session() as db:
            rec = await db.get(ExecutionRecord, execution_id)
            assert rec is not None
            assert rec.status == "PASS", rec.error_message
            rows = (
                await db.execute(
                    select(FactResult).where(FactResult.execution_id == execution_id)
                )
            ).scalars().all()
            assert len(rows) == 1, "真实 ANSWER_CONTRACT 必须写入一条 FactResult 子表"
            row = rows[0]
            subtable_dump = json.dumps(
                {
                    "label": row.label,
                    "expected": row.expected,
                    "actual": row.actual,
                    "reason": row.reason,
                    "evidence_ref": row.evidence_ref,
                },
                ensure_ascii=False,
            )
            for secret in (runtime_token, header_secret, cookie_secret):
                assert secret not in subtable_dump, f"FactResult 子表泄漏: {secret}"
            # 证明 evidence_ref 确实承载了目标回答片段，且密钥被替换而非丢失。
            assert row.evidence_ref and "***REDACTED***" in row.evidence_ref
            assert "账单 100" in row.evidence_ref
            # JSON 冗余列同样零明文。
            json_dump = json.dumps(rec.fact_results, ensure_ascii=False)
            for secret in (runtime_token, header_secret, cookie_secret):
                assert secret not in json_dump
    finally:
        await _cleanup_stack(created, execution_id)


# ---------------------------------------------------------------------- #
# 第 7 轮收口：阻断 C 动态模拟器 Prompt + Prompt 沙盒回放脱敏
# ---------------------------------------------------------------------- #
async def test_block_c_dynamic_simulator_prompt_redacted(monkeypatch, stack) -> None:
    """真实 _run_dynamic：第 2 轮发往模拟器 LLM 的历史 Prompt 零明文凭据。"""
    runtime_token = "RUNTIME-DYNAMIC-TOKEN-R7-556677"
    header_secret = "STATIC-DYNAMIC-HEADER-R7-778899"
    cookie_secret = "STATIC-DYNAMIC-COOKIE-R7-889900"

    def chat(payload: dict[str, Any], app: MockApp) -> tuple[int, dict[str, Any]]:
        count = app.calls.get("/chat", 0)
        if count <= 1:
            answer = (
                "本月账单 100 元，回显运行期与静态凭据："
                f"{runtime_token} / {header_secret} / {cookie_secret}"
            )
        else:
            answer = "明细如下：本月账单金额 100 元，共 1 笔，账期 2026-12。"
        return 200, {"answer": answer, "sessionId": "s-dynamic-redact"}

    stack["target"].routes["/chat"] = chat
    stack["target"].routes["/login"] = lambda _p, _s: (
        200,
        {"data": {"token": runtime_token}},
    )
    created = await _create_stack(
        target_url=stack["target_url"],
        gde_url=stack["gde_url"],
        async_enabled=False,
    )
    async with open_bypass_session() as db:
        env = await db.get(Environment, created["env_id"])
        assert env is not None
        env.headers_template = {
            "Authorization": f"Bearer {header_secret}",
            "Content-Type": "application/json",
        }
        env.cookies_template = {"sid": cookie_secret}
        env.pre_hooks = [
            {
                "step_id": "login",
                "enabled": True,
                "method": "POST",
                "path": "/login",
                "body": {},
                "extract": {"auth_token": {"source": "body", "expr": "$.data.token"}},
                "forward_cookies_across_hosts": False,
            }
        ]
        await db.commit()

    captured_prompts: list[str] = []

    class _CapturingSimulatorClient:
        def __init__(self, model: Any) -> None:
            self.model = model

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *exc_info: object) -> None:
            return None

        async def chat(self, messages: list[dict[str, str]], **_kwargs: Any) -> Any:
            prompt = "\n".join(str(item.get("content") or "") for item in messages)
            captured_prompts.append(prompt)
            if len(captured_prompts) == 1:
                payload = {
                    "thought": "继续追问账单明细",
                    "status": "CONTINUE",
                    "query": "请把本月账单明细也列出来",
                }
            else:
                payload = {
                    "thought": "目标已达成",
                    "status": "GOAL_ACHIEVED",
                    "query": "",
                }
            return SimpleNamespace(
                content=json.dumps(payload, ensure_ascii=False),
                prompt_tokens=5,
                completion_tokens=3,
                latency_ms=1.0,
            )

    monkeypatch.setattr(
        "billing_qa.services.engine.executor.LLMClient", _CapturingSimulatorClient
    )

    async def fake_load(db, snapshot, default_environment_id=None):
        env_id = default_environment_id or snapshot.get("environment_id")
        env = (
            await db.execute(
                select(Environment)
                .options(selectinload(Environment.variables))
                .where(Environment.id == env_id)
            )
        ).scalar_one()
        from billing_qa.services.adapter.target_api import EnvContext

        return ExecutionContext(
            env=EnvContext.from_orm(env),
            simulator_model=SimpleNamespace(
                id=None, name="sim-capture", model_name="mock/simulator"
            ),
            judge_models=[],
            simulator_prompt=(
                "用户目标：{{user_goal}}\n历史对话：\n{{chat_history}}\n"
                "请输出下一轮 JSON。"
            ),
            simulator_prompt_version=1,
            judge_prompt="",
            judge_prompt_version=None,
            judge_strategy="AVG",
            pass_threshold=60.0,
        )

    monkeypatch.setattr(
        "billing_qa.services.engine.executor.load_execution_context", fake_load
    )

    execution_id = await CaseExecutor().execute(
        case_id=created["case_id"],
        case_version=created["version"],
        snapshot={
            "case_type": "DYNAMIC_MULTI",
            "initial_query": "本月账单金额是多少？",
            "environment_id": created["env_id"],
            "max_turns": 2,
            "grading_mode": "LEGACY",
            "persona_description": "企业财务人员",
            "user_goal": "核对本月账单金额与明细",
            "hidden_context": [],
        },
        source="DEBUG",
    )
    try:
        assert len(captured_prompts) >= 2, "动态多轮必须至少两轮调用模拟器"
        prompt_dump = "\n".join(captured_prompts)
        for secret in (runtime_token, header_secret, cookie_secret):
            assert secret not in prompt_dump, f"模拟器 Prompt 泄漏: {secret}"
        # 证明历史确实进入第 2 轮 Prompt 且被就地替换，而不是整段丢失。
        assert "本月账单 100 元" in captured_prompts[0]
        assert "***REDACTED***" in captured_prompts[0]

        async with open_bypass_session() as db:
            rec = (
                await db.execute(
                    select(ExecutionRecord)
                    .where(ExecutionRecord.id == execution_id)
                    .options(selectinload(ExecutionRecord.turns))
                )
            ).scalar_one()
            assert rec.turns_used == 2
            assert rec.turns[1].input_source == "SIMULATOR"
            # 被测系统第二轮中文交互正常跑通，业务文本不受脱敏影响。
            assert "明细如下" in (rec.turns[1].final_answer or "")
            assert "账期 2026-12" in (rec.turns[1].final_answer or "")
            for turn in rec.turns:
                assert runtime_token not in (turn.rendered_prompt or "")
    finally:
        await _cleanup_stack(created, execution_id)


async def test_prompt_sandbox_replay_redacts_legacy_plaintext(
    monkeypatch, stack
) -> None:
    """Prompt 沙盒 SIMULATOR 回放：历史遗留明文 TurnTrace 在发送 LLM 前脱敏。"""
    from billing_qa.core.crypto import encrypt_value
    from billing_qa.models.environment import EnvironmentVariable
    from billing_qa.models.telemetry_provider import TelemetryProvider

    env_secret = "LEGACY-ENV-SECRET-R7-445566"
    header_secret = "LEGACY-HEADER-SECRET-R7-778811"
    cookie_secret = "LEGACY-COOKIE-SECRET-R7-998822"
    provider_secret = "LEGACY-PROVIDER-SECRET-R7-334455"

    created = await _create_stack(
        target_url=stack["target_url"],
        gde_url=stack["gde_url"],
        async_enabled=False,
    )
    execution_id: int | None = None
    try:
        async with open_bypass_session() as db:
            env = (
                await db.execute(
                    select(Environment)
                    .options(selectinload(Environment.variables))
                    .where(Environment.id == created["env_id"])
                )
            ).scalar_one()
            env.headers_template = {
                "Authorization": f"Bearer {header_secret}",
                "Content-Type": "application/json",
            }
            env.cookies_template = {"sid": cookie_secret}
            provider = await db.get(TelemetryProvider, created["provider_id"])
            assert provider is not None
            provider.auth_config = {"token_encrypted": encrypt_value(provider_secret)}
            db.add(
                EnvironmentVariable(
                    project_id=env.project_id,
                    environment_id=env.id,
                    key="LEGACY_API_TOKEN",
                    value_encrypted=encrypt_value(env_secret),
                    is_secret=True,
                )
            )
            record = ExecutionRecord(
                project_id=env.project_id,
                trace_uid=str(uuid.uuid4()),
                case_id=created["case_id"],
                case_version=created["version"],
                case_snapshot={
                    "case_type": "DYNAMIC_MULTI",
                    "user_goal": "回放旧执行并核对账单",
                    "persona_description": "企业财务人员",
                    "max_turns": 3,
                    "hidden_context": [],
                },
                environment_id=env.id,
                source="DEBUG",
                status="PASS",
                pass_flag=True,
                total_score=90.0,
                termination_status="COMPLETED",
                turns_used=2,
                started_at=now(),
                finished_at=now(),
            )
            db.add(record)
            await db.flush()
            legacy_echo = (
                f"账单 100 元，旧记录回显 {env_secret} / "
                f"{header_secret} / {cookie_secret} / {provider_secret}"
            )
            db.add_all(
                [
                    TurnTrace(
                        project_id=env.project_id,
                        execution_id=record.id,
                        turn_index=1,
                        query="本月账单金额是多少？",
                        input_source="INITIAL",
                        final_answer=legacy_echo,
                        session_id="s-legacy",
                    ),
                    TurnTrace(
                        project_id=env.project_id,
                        execution_id=record.id,
                        turn_index=2,
                        query="请列明细",
                        input_source="SIMULATOR",
                        final_answer=f"明细 100 元；{legacy_echo}",
                        session_id="s-legacy",
                    ),
                ]
            )
            await db.commit()
            execution_id = int(record.id)

        captured_prompts: list[str] = []

        class _CapturingSandboxClient:
            def __init__(self, model: Any) -> None:
                self.model = model

            async def __aenter__(self) -> Self:
                return self

            async def __aexit__(self, *exc_info: object) -> None:
                return None

            async def chat(self, messages: list[dict[str, str]], **_kwargs: Any) -> Any:
                captured_prompts.append(
                    "\n".join(str(item.get("content") or "") for item in messages)
                )
                payload = {
                    "thought": "回放下一轮",
                    "status": "CONTINUE",
                    "query": "请继续列出账期信息",
                }
                return SimpleNamespace(
                    content=json.dumps(payload, ensure_ascii=False),
                    prompt_tokens=4,
                    completion_tokens=2,
                    latency_ms=1.0,
                )

        monkeypatch.setattr(
            "billing_qa.api.v1.prompts.LLMClient", _CapturingSandboxClient
        )

        from billing_qa.main import app

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://t/api/v1", timeout=30
        ) as client:
            login = await client.post(
                "/auth/login", json={"username": "admin", "password": "admin123"}
            )
            assert login.status_code == 200, login.text
            headers = {
                "Authorization": f"Bearer {login.json()['access_token']}",
                "X-Project-Id": str(env.project_id),
            }
            prompts = await client.get(
                "/prompts", params={"page_size": 200}, headers=headers
            )
            assert prompts.status_code == 200, prompts.text
            simulator = next(
                item
                for item in prompts.json()["items"]
                if item["code"] == "SIM_DEFAULT_BILLING_USER"
            )
            response = await client.post(
                f"/prompts/{simulator['id']}/sandbox",
                json={"mode": "SIMULATOR", "execution_id": execution_id},
                headers=headers,
            )
        assert response.status_code == 200, response.text
        assert captured_prompts, "沙盒回放必须真实调用模拟器 LLM"
        prompt_dump = "\n".join(captured_prompts)
        for secret in (
            env_secret,
            header_secret,
            cookie_secret,
            provider_secret,
        ):
            assert secret not in prompt_dump, f"沙盒回放 Prompt 泄漏: {secret}"
            assert secret not in (response.json().get("rendered_prompt") or "")
        assert "账单 100 元" in prompt_dump
        assert "***REDACTED***" in prompt_dump
    finally:
        if execution_id is not None:
            await _cleanup_stack(created, execution_id)
        else:
            await _cleanup_stack(created)


def test_p3_add_secret_literal_avoids_template_and_short_year() -> None:
    """P3：裸凭据收集不纳入未渲染模板与短年份，正常长凭据仍完整脱敏。"""
    from billing_qa.services.capability.placeholders import REDACTED, redact_secrets
    from billing_qa.services.telemetry.secret_scope import _add_secret_literal

    out: set[str] = set()
    _add_secret_literal("Bearer {{auth_token}}", out)
    assert "{{auth_token}}" not in out
    assert "Bearer {{auth_token}}" in out

    out = set()
    _add_secret_literal("Bearer 2026", out)
    assert "2026" not in out
    assert redact_secrets("2026 年 12 月账单", out) == "2026 年 12 月账单"

    out = set()
    long_secret = "HEADER-TPL-SECRET-R6-1234567890"
    _add_secret_literal(f"Bearer {long_secret}", out)
    assert long_secret in out
    assert f"Bearer {long_secret}" in out
    assert redact_secrets(f"回显 {long_secret}", out) == f"回显 {REDACTED}"
