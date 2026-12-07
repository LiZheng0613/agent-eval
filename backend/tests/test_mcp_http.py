"""MCP Streamable HTTP 端到端协议测试（直连 FastAPI /mcp，无需真实网络端口）。

覆盖：

* ``POST /mcp``（无尾斜杠）直接 200，无 307；
* 33 Tools / 8 Resources / 5 Prompts 的注册契约、outputSchema 与 annotations；
* ``tools/call`` 返回 ``structuredContent`` + 兼容文本 + ResourceLink；
* Origin 防护：非法 Origin 403，白名单 / 无 Origin 放行；
* 用例域读写闭环（create → detail → revisions → update → delete）。
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from sqlalchemy import text

from agent_eval.db.session import SessionLocal
from agent_eval.main import app

pytestmark = pytest.mark.asyncio

MCP_PATH = "/mcp"
HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
    "MCP-Protocol-Version": "2025-06-18",
}

EXPECTED_TOOLS = {
    "get_dashboard_overview",
    "compare_environments",
    "get_fact_stats",
    "get_my_context",
    "manage_notifications",
    "list_notifications",
    "search_cases",
    "get_case_detail",
    "manage_case",
    "manage_case_governance",
    "manage_approvals",
    "get_case_revisions",
    "get_case_trend_and_compare",
    "debug_case_sandbox",
    "import_or_export_cases",
    "list_tasks",
    "create_task",
    "get_task_progress",
    "get_task_failures",
    "control_task",
    "update_task_config",
    "manage_case_flow",
    "list_executions",
    "get_execution_trace",
    "get_execution_raw_excerpt",
    "annotate_execution",
    "refresh_execution_telemetry",
    "export_results",
    "get_task_failure_summary",
    "get_task_export_info",
    "manage_environment",
    "manage_environment_variables_and_debug",
    "manage_model",
    "manage_prompt",
    "manage_telemetry_provider",
    "manage_caliber",
    "manage_candidate",
    "manage_capability_and_datasource",
    "manage_grader",
    "manage_maintenance",
    "manage_access_and_audit",
    "manage_ops_workers",
}

DESTRUCTIVE_TOOLS = {
    "manage_case",
    "manage_case_governance",
    "control_task",
    "manage_environment",
    "manage_environment_variables_and_debug",
    "manage_model",
    "manage_prompt",
    "manage_telemetry_provider",
    "manage_caliber",
    "manage_capability_and_datasource",
    "manage_maintenance",
    "manage_access_and_audit",
    "manage_case_flow",
    "manage_approvals",
    "manage_notifications",
    "manage_ops_workers",
}

RESOURCE_URIS = {
    "agent-eval://overview/dashboard",
    "agent-eval://me/projects",
    "agent-eval://me/inbox",
    "agent-eval://environments",
    "agent-eval://models",
    "agent-eval://prompts",
    "agent-eval://calibers",
    "agent-eval://capabilities",
}
RESOURCE_TEMPLATES = {
    "agent-eval://cases/{case_id}",
    "agent-eval://tasks/{task_id}",
    "agent-eval://executions/{execution_id}/trace",
}
PROMPT_NAMES = {
    "diagnose_failed_execution",
    "regression_release_report",
    "author_and_debug_case",
    "tune_prompt_and_verify",
    "ops_health_check",
    "triage_notification_alert",
}


async def _db_ready() -> bool:
    try:
        async with SessionLocal() as db:
            await db.execute(text("SELECT 1"))
        return True
    except Exception:  # pragma: no cover - 离线环境
        return False


@pytest.fixture(scope="module")
async def mcp_client() -> AsyncIterator[httpx.AsyncClient]:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用，跳过 MCP HTTP 集成测试")
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test", timeout=120
        ) as http:
            response = await http.post(
                MCP_PATH,
                headers=HEADERS,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {},
                        "clientInfo": {"name": "pytest", "version": "1.0"},
                    },
                },
                follow_redirects=False,
            )
            assert response.status_code == 200, response.text
            yield http


async def rpc(
    client: httpx.AsyncClient,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    request_id: int = 1,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    return await client.post(
        MCP_PATH,
        headers=headers or HEADERS,
        json={
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
            "params": params or {},
        },
        follow_redirects=False,
    )


async def call_tool(
    client: httpx.AsyncClient, name: str, arguments: dict[str, Any], request_id: int = 1
) -> dict[str, Any]:
    response = await rpc(
        client,
        "tools/call",
        {"name": name, "arguments": arguments},
        request_id=request_id,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert "error" not in body, body
    return body["result"]


async def test_post_mcp_no_redirect(mcp_client: httpx.AsyncClient) -> None:
    # 显式关闭重定向：若返回 307，状态码断言会直接失败
    response = await rpc(mcp_client, "tools/list", request_id=2)
    assert response.status_code == 200
    assert response.status_code != 307


async def test_tools_list_contract(mcp_client: httpx.AsyncClient) -> None:
    response = await rpc(mcp_client, "tools/list", request_id=3)
    tools = response.json()["result"]["tools"]
    names = {tool["name"] for tool in tools}
    assert names == EXPECTED_TOOLS
    assert len(tools) == 42
    for tool in tools:
        assert tool.get("title"), f"{tool['name']} 缺少中文 title"
        assert tool.get("inputSchema", {}).get("type") == "object"
        output_schema = tool.get("outputSchema")
        assert output_schema and output_schema.get("type") == "object"
        assert "summary" in output_schema.get("properties", {})
        annotations = tool.get("annotations") or {}
        assert isinstance(annotations.get("readOnlyHint"), bool)
        assert isinstance(annotations.get("destructiveHint"), bool)
        assert isinstance(annotations.get("idempotentHint"), bool)
        assert isinstance(annotations.get("openWorldHint"), bool)
    by_name = {tool["name"]: tool for tool in tools}
    for name in DESTRUCTIVE_TOOLS:
        assert by_name[name]["annotations"]["destructiveHint"] is True, name
    for name in ("get_dashboard_overview", "search_cases", "get_execution_trace"):
        assert by_name[name]["annotations"]["readOnlyHint"] is True, name


async def test_resources_and_prompts(mcp_client: httpx.AsyncClient) -> None:
    resources = (await rpc(mcp_client, "resources/list", request_id=4)).json()["result"][
        "resources"
    ]
    assert {str(item["uri"]) for item in resources} == RESOURCE_URIS
    templates = (
        await rpc(mcp_client, "resources/templates/list", request_id=5)
    ).json()["result"]["resourceTemplates"]
    assert {item["uriTemplate"] for item in templates} == RESOURCE_TEMPLATES
    prompts = (await rpc(mcp_client, "prompts/list", request_id=6)).json()["result"][
        "prompts"
    ]
    assert {item["name"] for item in prompts} == PROMPT_NAMES

    read = await rpc(
        mcp_client,
        "resources/read",
        {"uri": "agent-eval://environments"},
        request_id=7,
    )
    assert read.status_code == 200
    contents = read.json()["result"]["contents"]
    assert contents and contents[0]["mimeType"] == "application/json"
    assert "ok" in contents[0]["text"]

    prompt = await rpc(
        mcp_client,
        "prompts/get",
        {"name": "ops_health_check", "arguments": {"days": "7"}},
        request_id=8,
    )
    assert prompt.status_code == 200
    messages = prompt.json()["result"]["messages"]
    assert messages and "巡检" in messages[0]["content"]["text"]


async def test_tool_call_structured_content(mcp_client: httpx.AsyncClient) -> None:
    result = await call_tool(
        mcp_client, "list_notifications", {"limit": 5}, request_id=9
    )
    structured = result["structuredContent"]
    assert structured["ok"] is True
    assert isinstance(structured["summary"], str)
    assert result["content"][0]["type"] == "text"
    assert result["isError"] is False


async def test_origin_guard(mcp_client: httpx.AsyncClient) -> None:
    evil = await rpc(
        mcp_client,
        "tools/list",
        request_id=10,
        headers={**HEADERS, "Origin": "https://evil.example"},
    )
    assert evil.status_code == 403

    allowed = await rpc(
        mcp_client,
        "tools/list",
        request_id=11,
        headers={**HEADERS, "Origin": "http://localhost:5173"},
    )
    assert allowed.status_code == 200

    no_origin = await rpc(mcp_client, "tools/list", request_id=12)
    assert no_origin.status_code == 200


async def test_case_read_and_write_cycle(mcp_client: httpx.AsyncClient) -> None:
    code = f"MCP-PYTEST-{uuid.uuid4().hex[:8]}"
    created = await call_tool(
        mcp_client,
        "manage_case",
        {
            "action": "create",
            "payload": {
                "code": code,
                "name": "MCP pytest 用例",
                "case_type": "SINGLE",
                "priority": "P2",
                "query": "订单 A2024001 的含税金额是多少？",
                "expected_answer": "¥12,345.67",
            },
        },
        request_id=13,
    )
    assert created["structuredContent"]["ok"] is True, created
    case_id = created["structuredContent"]["data"]["case"]["id"]
    try:
        detail = await call_tool(
            mcp_client, "get_case_detail", {"case_id": case_id}, request_id=14
        )
        assert detail["structuredContent"]["data"]["case"]["code"] == code

        case_resource = await rpc(
            mcp_client,
            "resources/read",
            {"uri": f"agent-eval://cases/{case_id}"},
            request_id=140,
        )
        assert case_resource.status_code == 200
        contents = case_resource.json()["result"]["contents"]
        assert contents and code in contents[0]["text"]

        updated = await call_tool(
            mcp_client,
            "manage_case",
            {
                "action": "update",
                "case_id": case_id,
                "payload": {"name": "MCP pytest 用例(改名)", "change_summary": "改名"},
            },
            request_id=15,
        )
        assert updated["structuredContent"]["data"]["case"]["current_version"] == 2

        revisions = await call_tool(
            mcp_client,
            "get_case_revisions",
            {"case_id": case_id},
            request_id=16,
        )
        assert revisions["structuredContent"]["data"]["items"]
    finally:
        deleted = await call_tool(
            mcp_client,
            "manage_case",
            {"action": "delete", "case_id": case_id},
            request_id=17,
        )
        assert deleted["structuredContent"]["ok"] is True


async def test_tool_error_is_structured(mcp_client: httpx.AsyncClient) -> None:
    result = await call_tool(
        mcp_client,
        "get_case_detail",
        {"case_id": 99999999},
        request_id=18,
    )
    structured = result["structuredContent"]
    assert structured["ok"] is False
    assert structured["error"]["status_code"] == 404
    assert result["isError"] is True


async def test_dashboard_and_infra_domain_actions(
    mcp_client: httpx.AsyncClient,
) -> None:
    calls = [
        ("get_dashboard_overview", {"hours": 24, "days": 7}, 20),
        ("compare_environments", {"days": 7}, 21),
        ("get_fact_stats", {"limit": 5}, 22),
        ("search_cases", {"page_size": 3}, 23),
        ("list_tasks", {"page_size": 3}, 24),
        ("list_executions", {"page_size": 3}, 25),
        ("manage_environment", {"action": "list", "page_size": 3}, 26),
        ("manage_model", {"action": "list", "page_size": 3}, 27),
        ("manage_prompt", {"action": "list", "page_size": 3}, 28),
        ("manage_caliber", {"action": "list", "page_size": 3}, 29),
        (
            "manage_capability_and_datasource",
            {"action": "list_sources", "page_size": 3},
            30,
        ),
        ("manage_grader", {"action": "list_mutants"}, 31),
        ("manage_maintenance", {"action": "get_retention"}, 32),
        ("manage_access_and_audit", {"action": "list_users", "page_size": 3}, 33),
    ]
    for name, arguments, request_id in calls:
        result = await call_tool(mcp_client, name, arguments, request_id=request_id)
        assert result["structuredContent"]["ok"] is True, (name, result)


async def test_search_cases_returns_compact_summary(mcp_client: httpx.AsyncClient) -> None:
    result = await call_tool(
        mcp_client, "search_cases", {"page_size": 5}, request_id=40
    )
    items = result["structuredContent"]["data"]["items"]
    assert items
    sample = items[0]
    for field in ("id", "code", "name", "case_type", "status", "updated_at"):
        assert field in sample
    for heavy in (
        "turns",
        "answer_envelope",
        "response_contract",
        "expected_rules",
        "hidden_context",
        "query",
    ):
        assert heavy not in sample
