"""DEEP_LOGIC_AUDIT_REPORT 修复 · Wave 4 复现测试：MCP 工具与前后端交互一致性。

覆盖：D6-01 / D6-02 / D6-03 / D6-04 / D6-05 / D6-06 / D6-07。
路由类验证基于真实 FastAPI 路由表（``app.routes``），FakeClient 仅用于捕获 MCP 侧请求参数。
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import delete

from agent_eval.core.context import mcp_project_id_var, mcp_token_scope_type_var
from agent_eval.db.session import SessionLocal
from agent_eval.main import app
from agent_eval.mcp.tools import admin as admin_tool
from agent_eval.mcp.tools import case_flow as case_flow_tool
from agent_eval.mcp.tools.infra import manage_environment
from agent_eval.mcp.tools.ops import capability_and_datasource, manage_candidate
from agent_eval.models.case_triage import CaseTriage
from agent_eval.models.execution import ExecutionRecord
from agent_eval.models.task import BatchTask
from agent_eval.models.test_case import TestCase

pytestmark = pytest.mark.asyncio

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND = REPO_ROOT / "backend" / "agent_eval"


class _CaptureClient:
    """记录 MCP 侧发出的 REST 请求；对 /approvals 等真实路由可转发到 ASGI 应用。"""

    def __init__(self, responses: dict[tuple[str, str], Any] | None = None) -> None:
        self.responses = responses or {}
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
        self.calls.append((method.upper(), path, {"params": params, "json": json_body}))
        return self.responses.get((method.upper(), path), {"ok": True, "count": 1})


def _route_methods(path: str) -> set[str]:
    """在真实 FastAPI 路由表（OpenAPI paths）中解析 ``path`` 可接受的方法（空集合 = 路由不存在）。"""
    methods: set[str] = set()
    for pattern, operations in app.openapi()["paths"].items():
        regex = re.compile(
            "^" + re.sub(r"\{(\w+)\}", r"(?P<\1>[^/]+)", pattern).replace("/api/v1", "") + "$"
        )
        if regex.match(path):
            methods.update(str(m).upper() for m in operations)
    return methods


# ---------------------------------------------------------------------- #
# D6-01：manage_candidate(transfer_to_dev) 对齐统一审批
# ---------------------------------------------------------------------- #
async def test_d6_01_transfer_to_dev_submits_case_transfer_approval() -> None:
    client = _CaptureClient(
        {
            ("GET", "/candidates/8"): {"id": 8},
            ("POST", "/approvals"): {"count": 1, "items": [{"id": 77}]},
        }
    )
    first = await manage_candidate(
        client, action="transfer_to_dev", candidate_id=8, payload={"note": "请开发复现"}
    )
    assert first.data["confirm_required"] is True
    assert all(m != "POST" for m, _p, _b in client.calls), "确认前不得发起写请求"
    result = await manage_candidate(
        client,
        action="transfer_to_dev",
        candidate_id=8,
        payload={"note": "请开发复现"},
        confirm_token=first.data["confirm_token"],
    )
    assert result.ok is True
    posts = [(m, p, b) for m, p, b in client.calls if m == "POST"]
    assert len(posts) == 1
    method, path, body = posts[0]
    assert (method, path) == ("POST", "/approvals")
    assert body["json"] == {"kind": "CASE_TRANSFER", "candidate_id": 8, "note": "请开发复现"}


def test_d6_01_rest_route_table_has_no_transfer_to_dev_endpoint() -> None:
    assert "POST" in _route_methods("/approvals")
    assert _route_methods("/case-flow/candidates/8/transfer-to-dev") == set()
    audit_source = (BACKEND / "core" / "audit.py").read_text(encoding="utf-8")
    assert "/case-flow/candidates/" not in audit_source, "audit.py 的死正则必须清理"
    ops_source = (BACKEND / "mcp" / "tools" / "ops.py").read_text(encoding="utf-8")
    assert "/case-flow/candidates/{candidate_id}/transfer-to-dev" not in ops_source


# ---------------------------------------------------------------------- #
# D6-02：manage_case_flow(sync_upstream) 指向已停用端点
# ---------------------------------------------------------------------- #
async def test_d6_02_sync_upstream_is_no_longer_an_mcp_action() -> None:
    import typing

    actions = typing.get_args(case_flow_tool.Actions)
    assert "sync_upstream" not in actions
    assert {"list_upstream_updates", "get_upstream_diff", "ignore_upstream"} <= set(actions)
    client = _CaptureClient()
    with pytest.raises(ValueError):
        await case_flow_tool.manage_case_flow_impl(client, action="sync_upstream", case_id=3)
    assert client.calls == []


def test_d6_02_pull_disabled_message_points_to_real_route() -> None:
    source = (BACKEND / "api" / "v1" / "case_flow.py").read_text(encoding="utf-8")
    assert "/api/v1/case-flow/transfers" not in source
    assert "POST /api/v1/approvals，kind=CASE_TRANSFER" in source
    assert _route_methods("/case-flow/transfers") == set()


# ---------------------------------------------------------------------- #
# D6-03：manage_capability_and_datasource(deprecate) 路由
# ---------------------------------------------------------------------- #
async def test_d6_03_deprecate_routes_to_real_endpoints() -> None:
    client = _CaptureClient(
        {
            ("GET", "/data-sources/5/impact"): {"projects": [1]},
            ("GET", "/capabilities/9/impact"): {"projects": [1]},
            ("POST", "/data-sources/5/deprecate"): {"id": 5, "deprecated": True},
            ("POST", "/capabilities/9/deprecate"): {"id": 9, "deprecated": True},
        }
    )
    pending_source = await capability_and_datasource(
        client, action="deprecate", source_id=5
    )
    assert pending_source.data["confirm_required"] is True
    done_source = await capability_and_datasource(
        client,
        action="deprecate",
        source_id=5,
        confirm_token=pending_source.data["confirm_token"],
    )
    assert done_source.ok is True
    assert client.calls[-1][:2] == ("POST", "/data-sources/5/deprecate")

    pending_cap = await capability_and_datasource(client, action="deprecate", capability_id=9)
    done_cap = await capability_and_datasource(
        client,
        action="deprecate",
        capability_id=9,
        confirm_token=pending_cap.data["confirm_token"],
    )
    assert done_cap.ok is True
    assert client.calls[-1][:2] == ("POST", "/capabilities/9/deprecate")


def test_d6_03_rest_route_table_registers_deprecate() -> None:
    assert "POST" in _route_methods("/data-sources/5/deprecate")
    assert "POST" in _route_methods("/capabilities/9/deprecate")


# ---------------------------------------------------------------------- #
# D6-04：前端 /trace?execution= 兼容重定向
# ---------------------------------------------------------------------- #
def test_d6_04_frontend_router_has_trace_compat_redirect() -> None:
    source = (REPO_ROOT / "frontend" / "src" / "router.ts").read_text(encoding="utf-8")
    assert "path: '/trace'" in source
    assert "/traces/${execution}" in source
    assert "to.query.execution" in source
    # 兼容路由必须位于兜底路由之前，否则永远匹配不到
    assert source.index("path: '/trace'") < source.index("path: '/:pathMatch(.*)*'")


def test_d6_04_backend_deep_link_contract_unchanged() -> None:
    from agent_eval.mcp.formatter import trace_web_url

    assert trace_web_url(9) is None or trace_web_url(9).endswith("/trace?execution=9")


# ---------------------------------------------------------------------- #
# D6-05：mask_secrets=False 与删除类动作的 confirm_token 指纹冲突
# ---------------------------------------------------------------------- #
async def test_d6_05_delete_with_unmask_does_not_loop_forever() -> None:
    client = _CaptureClient(
        {
            ("GET", "/environments/5/usage"): {"case_count": 0},
            ("DELETE", "/environments/5"): {"deleted": True},
        }
    )
    first = await manage_environment(
        client, action="delete", env_id=5, mask_secrets=False
    )
    assert first.data["confirm_required"] is True
    assert "删除" in first.summary, "删除类动作应直接进入删除确认，而不是 unmask 确认"
    second = await manage_environment(
        client,
        action="delete",
        env_id=5,
        mask_secrets=False,
        confirm_token=first.data["confirm_token"],
    )
    assert second.ok is True, second.summary
    assert ("DELETE", "/environments/5") in {(m, p) for m, p, _b in client.calls}
    # 读动作仍然保留 unmask 两阶段确认（MCP-08 不变）
    reader = _CaptureClient({("GET", "/environments/5"): {"id": 5}})
    pending = await manage_environment(reader, action="get", env_id=5, mask_secrets=False)
    assert pending.data["confirm_required"] is True and "明文" in pending.summary


def test_d6_05_unmask_required_semantics() -> None:
    from agent_eval.mcp.tools import unmask_required

    assert unmask_required(False, "get") is True
    assert unmask_required(False, "delete") is False
    # R5-A03：publish_to_domain 可回显环境明文密钥，不得豁免 unmask 确认
    assert unmask_required(False, "publish_to_domain") is True
    assert unmask_required(True, "get") is False


# ---------------------------------------------------------------------- #
# D6-06：manage_maintenance 补齐项目参数与 project_scope
# ---------------------------------------------------------------------- #
class _FakeMcp:
    def __init__(self) -> None:
        self.tools: dict[str, Any] = {}

    def tool(self, **kwargs: Any):
        def _decorator(fn: Any) -> Any:
            self.tools[str(kwargs.get("name"))] = fn
            return fn

        return _decorator


async def _maintenance_tool() -> Any:
    fake = _FakeMcp()
    admin_tool.register(fake, _CaptureClient())  # type: ignore[arg-type]
    return fake.tools["manage_maintenance"]


async def test_d6_06_manage_maintenance_requires_project_for_global_token() -> None:
    tool = await _maintenance_tool()
    scope_token = mcp_token_scope_type_var.set("GLOBAL")
    project_token = mcp_project_id_var.set(None)
    try:
        result = await tool(action="get_retention")
        # guarded() 把 BackendError 转为结构化错误结果
        text = str(result)
        assert "MCP_PROJECT_REQUIRED" in text or "未绑定项目" in text
    finally:
        mcp_project_id_var.reset(project_token)
        mcp_token_scope_type_var.reset(scope_token)


async def test_d6_06_manage_maintenance_accepts_project_code() -> None:
    client = _CaptureClient({("GET", "/maintenance/retention"): {"execution": 30}})
    fake = _FakeMcp()
    admin_tool.register(fake, client)  # type: ignore[arg-type]
    tool = fake.tools["manage_maintenance"]
    scope_token = mcp_token_scope_type_var.set("GLOBAL")
    project_token = mcp_project_id_var.set(None)
    seen: list[Any] = []

    original = client.request_json

    async def _spy(*args: Any, **kwargs: Any) -> Any:
        seen.append(mcp_project_id_var.get())
        return await original(*args, **kwargs)

    client.request_json = _spy  # type: ignore[method-assign]
    try:
        result = await tool(action="get_retention", project_code="ask-bill-dev")
        assert "MCP_PROJECT_REQUIRED" not in str(result)
        assert client.calls and client.calls[0][:2] == ("GET", "/maintenance/retention")
        assert seen and int(seen[0] or 0) > 0, "project_code 必须被解析为项目上下文"
    finally:
        mcp_project_id_var.reset(project_token)
        mcp_token_scope_type_var.reset(scope_token)


def test_d6_06_manage_maintenance_signature_exposes_project_params() -> None:
    source = (BACKEND / "mcp" / "tools" / "admin.py").read_text(encoding="utf-8")
    start = source.index('name="manage_maintenance",\n        title=')
    block = source[start : source.index('name="manage_access_and_audit"', start)]
    assert "project_id: int | None = None" in block
    assert "project_code: str | None = None" in block
    assert "project_scope(project_id, project_code)" in block


# ---------------------------------------------------------------------- #
# D6-07：分诊推送 execution_annotation 补齐 execution 载荷
# ---------------------------------------------------------------------- #
async def test_d6_07_triage_update_event_carries_execution_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_eval.core.event_bus import event_bus

    captured: list[dict[str, Any]] = []

    async def _capture(topic: Any, event: dict[str, Any], *args: Any, **kwargs: Any) -> None:
        if isinstance(event, dict) and event.get("type") == "execution_annotation":
            captured.append(dict(event))

    monkeypatch.setattr(event_bus, "publish", _capture)
    marker = uuid.uuid4().hex[:8]
    now = datetime.now()
    case_id = task_id = execution_id = 0
    try:
        async with SessionLocal() as db:
            case = TestCase(
                code=f"R3TRI-{marker}",
                name=f"pytest D6-07 {marker}",
                case_type="SINGLE",
                status="ACTIVE",
                priority="P1",
                tags=["triage", "pytest"],
                owner="admin",
                current_version=1,
                dedupe_hash=f"r3tri-{marker}",
                expected_answer="ok",
            )
            db.add(case)
            await db.flush()
            case_id = int(case.id)
            task = BatchTask(
                code=f"R3TRI-TASK-{marker}",
                name=f"pytest D6-07 task {marker}",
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
                trace_uid=f"trace-r3tri-{marker}",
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
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as client:
            resp = await client.post(
                "/auth/login", json={"username": "admin", "password": "admin123"}
            )
            assert resp.status_code == 200, resp.text
            client.headers["Authorization"] = f"Bearer {resp.json()['access_token']}"
            items = await client.get(f"/tasks/{task_id}/triage/items")
            assert items.status_code == 200, items.text
            version = items.json()["items"][0]["triage"]["version"]
            updated = await client.patch(
                f"/tasks/{task_id}/triage/items/{execution_id}",
                json={"stage": "DONE", "issue_type": "SYSTEM", "root_cause": "超时", "note": "n", "version": version},
            )
            assert updated.status_code == 200, updated.text
        assert captured, "分诊更新必须推送 execution_annotation"
        event = captured[-1]
        assert event["task_id"] == task_id and event["execution_id"] == execution_id
        assert isinstance(event.get("execution"), dict), "前端只认带 execution 载荷的事件"
        assert event["execution"]["id"] == execution_id
        assert event["execution"]["manual_issue_type"] == "SYSTEM"
    finally:
        async with SessionLocal() as db:
            if execution_id:
                await db.execute(delete(CaseTriage).where(CaseTriage.execution_id == execution_id))
                await db.execute(delete(ExecutionRecord).where(ExecutionRecord.id == execution_id))
            if task_id:
                await db.execute(delete(BatchTask).where(BatchTask.id == task_id))
            if case_id:
                await db.execute(delete(TestCase).where(TestCase.id == case_id))
            await db.commit()
