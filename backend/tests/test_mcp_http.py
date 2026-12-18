"""MCP Streamable HTTP 端到端协议测试（直连 FastAPI /mcp，无需真实网络端口）。

覆盖：

* ``POST /mcp``（无尾斜杠）直接 200，无 307；
* 42 Tools / 12 Resources / 6 Prompts 的注册契约、outputSchema 与 annotations；
* ``tools/call`` 返回 ``structuredContent`` + 兼容文本 + ResourceLink；
* Origin 防护：非法 Origin 403，白名单 / 无 Origin 放行；
* 用例域读写闭环（create → detail → revisions → update → delete）。
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from sqlalchemy import delete, select, text

from agent_eval.db.session import SessionLocal, open_bypass_session
from agent_eval.main import app
from agent_eval.models.user import SysAuditLog, SysUser, sys_user_role
from agent_eval.models.workspace import Project, ProjectMember, SysApiToken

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
    "agent-eval://tasks/{task_id}/failure-summary",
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


# --------------------------------------------------------------------------- #
# MCP-02 / MCP-04 / MCP-05：USER 令牌连接级项目绑定与返回值回显
# --------------------------------------------------------------------------- #


async def _mint_user_pat(
    allowed_codes: list[str], *, scopes: list[str] | None = None
) -> dict:
    """签发一枚 USER 令牌：持有人是 ask-bill-dev / ask-bill-qa 的 PROJECT_RUNNER。"""
    from test_rbac_and_onboarding import _login, _make_user

    suffix = uuid.uuid4().hex[:8]
    username = f"mcp_user_pat_{suffix}"
    async with open_bypass_session() as db:
        user = await _make_user(
            db,
            username,
            project_memberships=(
                ("ask-bill-dev", "PROJECT_RUNNER"),
                ("ask-bill-qa", "PROJECT_RUNNER"),
            ),
        )
        user_id = int(user.id)
        project_ids = {
            code: int(
                await db.scalar(select(Project.id).where(Project.code == code))
            )
            for code in ("ask-bill-dev", "ask-bill-qa")
        }
        await db.commit()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as api:
        _, headers = await _login(api, username)
        minted = await api.post(
            "/auth/tokens",
            headers=headers,
            json={
                "name": "mcp-user-pat",
                "scopes": scopes or ["case:read"],
                "scope_type": "USER",
                "allowed_project_ids": [project_ids[code] for code in allowed_codes],
                "expires_in_days": 30,
            },
        )
        assert minted.status_code == 201, minted.text
        body = minted.json()
    return {
        "username": username,
        "user_id": user_id,
        "token_id": int(body["id"]),
        "raw": body["token"],
        "dev_id": project_ids["ask-bill-dev"],
        "qa_id": project_ids["ask-bill-qa"],
    }


async def _revoke_user_pat(world: dict) -> None:
    async with open_bypass_session() as db:
        await db.execute(delete(SysApiToken).where(SysApiToken.id == world["token_id"]))
        await db.execute(delete(ProjectMember).where(ProjectMember.user_id == world["user_id"]))
        await db.execute(
            delete(sys_user_role).where(sys_user_role.c.user_id == world["user_id"])
        )
        await db.execute(delete(SysUser).where(SysUser.id == world["user_id"]))
        await db.commit()


async def _mint_global_pat(*, scopes: list[str] | None = None) -> dict:
    """由系统管理员签发一枚 GLOBAL 令牌（持有默认项目上下文不参与断言）。"""
    from agent_eval.core.config import settings

    async with open_bypass_session() as db:
        project_ids = {
            code: int(await db.scalar(select(Project.id).where(Project.code == code)))
            for code in ("ask-bill-dev", "ask-bill-qa")
        }
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as api:
        login = await api.post(
            "/auth/login",
            json={"username": settings.admin_username, "password": settings.admin_password},
        )
        assert login.status_code == 200, login.text
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        minted = await api.post(
            "/auth/tokens",
            headers=headers,
            json={
                "name": "mcp-global",
                "scopes": scopes
                or ["case:read", "task:read", "stats:read", "execution:read", "dashboard:read"],
                "scope_type": "GLOBAL",
                "expires_in_days": 1,
            },
        )
        assert minted.status_code == 201, minted.text
        body = minted.json()
    return {
        "token_id": int(body["id"]),
        "raw": body["token"],
        "dev_id": project_ids["ask-bill-dev"],
        "qa_id": project_ids["ask-bill-qa"],
    }


async def _revoke_global_pat(world: dict) -> None:
    async with open_bypass_session() as db:
        await db.execute(delete(SysApiToken).where(SysApiToken.id == world["token_id"]))
        await db.commit()


def _pat_headers(world: dict, **extra: str) -> dict[str, str]:
    return {**HEADERS, "Authorization": f"Bearer {world['raw']}", **extra}


async def test_user_token_requires_explicit_project_and_never_falls_back(
    mcp_client: httpx.AsyncClient,
) -> None:
    """T03 / T08（MCP-02 / MCP-04）：USER 令牌未绑定连接项目时，不传项目参数必须返回
    ``MCP_PROJECT_REQUIRED``，绝不静默回退到 ``DEFAULT_PROJECT_CODE``。"""
    # A4-06：tools/list 按读权限 scope 精确裁剪，验证项目绑定错误时需同时具备
    # search_cases(case:read) 与 list_tasks(task:read) 工具可见性。
    world = await _mint_user_pat(["ask-bill-dev"], scopes=["case:read", "task:read"])
    try:
        headers = _pat_headers(world)
        init = await rpc(mcp_client, "initialize", {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "pytest", "version": "1.0"},
        }, request_id=90, headers=headers)
        assert init.status_code == 200, init.text
        # 连接未绑定项目 + 未显式传参：400 MCP_PROJECT_REQUIRED（而不是落到默认项目）
        for request_id, name, arguments in (
            (91, "search_cases", {}),
            (92, "list_tasks", {"page_size": 1}),
        ):
            response = await rpc(
                mcp_client,
                "tools/call",
                {"name": name, "arguments": arguments},
                request_id=request_id,
                headers=headers,
            )
            assert response.status_code == 200, response.text
            result = response.json()["result"]
            assert result["isError"] is True, result
            assert result["structuredContent"]["error"]["code"] == "MCP_PROJECT_REQUIRED"
            assert result["structuredContent"]["error"]["status_code"] == 400
        # 显式传入白名单内项目：正常执行
        explicit = await rpc(
            mcp_client,
            "tools/call",
            {"name": "search_cases", "arguments": {"page_size": 1, "project_id": world["dev_id"]}},
            request_id=93,
            headers=headers,
        )
        assert explicit.status_code == 200, explicit.text
        explicit_result = explicit.json()["result"]
        assert explicit_result["structuredContent"]["ok"] is True, explicit_result
        assert explicit_result["structuredContent"]["project"]["id"] == world["dev_id"]
        # 白名单外项目：拒绝
        denied = await rpc(
            mcp_client,
            "tools/call",
            {"name": "search_cases", "arguments": {"project_id": world["qa_id"]}},
            request_id=94,
            headers=headers,
        )
        denied_result = denied.json()["result"]
        assert denied_result["isError"] is True
        assert denied_result["structuredContent"]["error"]["code"] == "MCP_PROJECT_LOCKED"
    finally:
        await _revoke_user_pat(world)


async def test_global_token_requires_explicit_project_and_can_cross_project(
    mcp_client: httpx.AsyncClient,
) -> None:
    """GLOBAL 令牌未绑定连接项目时：项目级工具必须显式传项目（不回退默认项目），
    并可在同一次连接内访问不同项目。"""
    world = await _mint_global_pat()
    try:
        headers = {**HEADERS, "Authorization": f"Bearer {world['raw']}"}
        for request_id, name, arguments in (
            (107, "search_cases", {}),
            (108, "get_dashboard_overview", {}),
        ):
            response = await rpc(
                mcp_client,
                "tools/call",
                {"name": name, "arguments": arguments},
                request_id=request_id,
                headers=headers,
            )
            assert response.status_code == 200, response.text
            result = response.json()["result"]
            assert result["isError"] is True, result
            error = result["structuredContent"]["error"]
            assert error["code"] == "MCP_PROJECT_REQUIRED"
            assert error["status_code"] == 400
        for request_id, code in ((109, "ask-bill-dev"), (110, "ask-bill-qa")):
            response = await rpc(
                mcp_client,
                "tools/call",
                {"name": "search_cases", "arguments": {"page_size": 1, "project_code": code}},
                request_id=request_id,
                headers=headers,
            )
            content = response.json()["result"]["structuredContent"]
            assert content["ok"] is True, content
            assert content["project"]["code"] == code
        # 连接头显式绑定项目后，不传参数也可按绑定项目执行
        bound = await rpc(
            mcp_client,
            "tools/call",
            {"name": "search_cases", "arguments": {"page_size": 1}},
            request_id=111,
            headers={**headers, "X-Project-Id": str(world["dev_id"])},
        )
        bound_content = bound.json()["result"]["structuredContent"]
        assert bound_content["ok"] is True, bound_content
        assert bound_content["project"]["id"] == world["dev_id"]
    finally:
        await _revoke_global_pat(world)


async def test_user_token_connection_project_must_be_in_whitelist(
    mcp_client: httpx.AsyncClient,
) -> None:
    """T04（MCP-02）：USER 令牌连接头指定的项目不在白名单内时，握手即 403。"""
    world = await _mint_user_pat(["ask-bill-dev"])
    try:
        for request_id, extra in (
            (95, {"X-Project-Id": str(world["qa_id"])}),
            (96, {"X-Project-Code": "ask-bill-qa"}),
        ):
            response = await rpc(
                mcp_client,
                "initialize",
                {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "pytest", "version": "1.0"},
                },
                request_id=request_id,
                headers=_pat_headers(world, **extra),
            )
            assert response.status_code == 403, response.text
            assert response.json()["code"] == "MCP_PROJECT_LOCKED"
        # 白名单内的项目头：允许握手
        allowed = await rpc(
            mcp_client,
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "pytest", "version": "1.0"},
            },
            request_id=97,
            headers=_pat_headers(world, **{"X-Project-Id": str(world["dev_id"])}),
        )
        assert allowed.status_code == 200, allowed.text
    finally:
        await _revoke_user_pat(world)


async def test_bound_user_token_cannot_switch_project_by_argument(
    mcp_client: httpx.AsyncClient,
) -> None:
    """T05（MCP-02）：连接头绑定项目后，工具参数不能切换到其他项目（即使该项目在白名单内）。"""
    world = await _mint_user_pat(["ask-bill-dev", "ask-bill-qa"])
    try:
        headers = _pat_headers(world, **{"X-Project-Id": str(world["dev_id"])})
        switched = await rpc(
            mcp_client,
            "tools/call",
            {"name": "search_cases", "arguments": {"project_id": world["qa_id"]}},
            request_id=98,
            headers=headers,
        )
        switched_result = switched.json()["result"]
        assert switched_result["isError"] is True, switched_result
        assert switched_result["structuredContent"]["error"]["code"] == "MCP_PROJECT_LOCKED"
        # 与绑定项目一致：放行
        same = await rpc(
            mcp_client,
            "tools/call",
            {"name": "search_cases", "arguments": {"page_size": 1, "project_id": world["dev_id"]}},
            request_id=99,
            headers=headers,
        )
        same_result = same.json()["result"]
        assert same_result["structuredContent"]["ok"] is True, same_result
    finally:
        await _revoke_user_pat(world)


async def test_tool_result_echoes_effective_project(mcp_client: httpx.AsyncClient) -> None:
    """T28（MCP-05）：工具返回值统一回显本次调用实际生效的项目。"""
    world = await _mint_user_pat(["ask-bill-dev"])
    try:
        for request_id, extra, arguments in (
            (100, {"X-Project-Id": str(world["dev_id"])}, {"page_size": 1}),
            (101, {}, {"page_size": 1, "project_code": "ask-bill-dev"}),
        ):
            response = await rpc(
                mcp_client,
                "tools/call",
                {"name": "search_cases", "arguments": arguments},
                request_id=request_id,
                headers=_pat_headers(world, **extra),
            )
            assert response.status_code == 200, response.text
            content = response.json()["result"]["structuredContent"]
            assert content["ok"] is True, content
            assert content["project"] == {
                "id": world["dev_id"],
                "code": "ask-bill-dev",
                "name": content["project"]["name"],
            }
            assert content["project"]["name"]
        # get_my_context 区分连接绑定项目与生效项目，并提示「已绑定不可切换」
        context = await rpc(
            mcp_client,
            "tools/call",
            {"name": "get_my_context", "arguments": {}},
            request_id=103,
            headers=_pat_headers(world, **{"X-Project-Id": str(world["dev_id"])}),
        )
        token_info = context.json()["result"]["structuredContent"]["data"]["token"]
        assert token_info["connection_locked"] is True
        assert token_info["connection_bound_project_id"] == world["dev_id"]
        assert token_info["allowed_project_ids"] == [world["dev_id"]]
    finally:
        await _revoke_user_pat(world)


# --------------------------------------------------------------------------- #
# MCP-07：工具调用审计与调用通道区分（审计报告 T24-T27）
# --------------------------------------------------------------------------- #

MCP_AUDIT_SECRET_MARKER = "SUPER-SECRET-ARG-VALUE-7f3a"


async def test_user_token_reads_cross_project_inbox_without_project(
    mcp_client: httpx.AsyncClient,
) -> None:
    """通知收件箱是用户级自服务，不属于项目级工具：未绑定连接项目的 USER 令牌无需传项目即可读取，
    且不会被过滤到某个项目或回退到默认项目。"""
    world = await _mint_user_pat(
        ["ask-bill-dev"], scopes=["case:read", "notification:read"]
    )
    try:
        headers = _pat_headers(world)
        for request_id, name, arguments in (
            (104, "list_notifications", {"limit": 5, "compact": True}),
            (105, "manage_notifications", {"action": "inbox", "limit": 5, "compact": True}),
        ):
            response = await rpc(
                mcp_client,
                "tools/call",
                {"name": name, "arguments": arguments},
                request_id=request_id,
                headers=headers,
            )
            assert response.status_code == 200, response.text
            content = response.json()["result"]["structuredContent"]
            assert content["ok"] is True, content
            assert content.get("error") is None
        # 项目级工具仍然必须显式传项目
        blocked = await rpc(
            mcp_client,
            "tools/call",
            {"name": "search_cases", "arguments": {}},
            request_id=106,
            headers=headers,
        )
        blocked_content = blocked.json()["result"]["structuredContent"]
        assert blocked_content["error"]["code"] == "MCP_PROJECT_REQUIRED"
    finally:
        await _revoke_user_pat(world)


async def _mcp_audit_rows(**filters: Any) -> list[SysAuditLog]:
    async with open_bypass_session() as db:
        stmt = select(SysAuditLog).where(SysAuditLog.action == "mcp.tool.call")
        for column, value in filters.items():
            stmt = stmt.where(getattr(SysAuditLog, column) == value)
        rows = (await db.execute(stmt.order_by(SysAuditLog.id.desc()).limit(20))).scalars().all()
        return list(rows)


async def _purge_mcp_audit_rows(marker: str) -> None:
    async with open_bypass_session() as db:
        await db.execute(
            delete(SysAuditLog).where(SysAuditLog.path.like(f"%{marker}%"))
        )
        await db.commit()


async def test_every_tool_call_is_audited_without_argument_values(mcp_client: httpx.AsyncClient) -> None:
    """T24 / T26（MCP-07）：每次工具调用落一条审计，记录工具名 / 参数名 / 调用通道，但不记录参数值。"""
    marker = f"audit-{uuid.uuid4().hex[:8]}"
    try:
        await call_tool(mcp_client, "search_cases", {"page_size": 1, "keyword": marker}, request_id=110)
        await call_tool(mcp_client, "search_cases", {"page_size": 1, "keyword": MCP_AUDIT_SECRET_MARKER}, request_id=111)
        rows = await _mcp_audit_rows(resource="mcp_tool")
        assert rows, "工具调用必须落审计"
        latest = rows[0]
        assert latest.action == "mcp.tool.call"
        assert latest.resource_id == "search_cases"
        assert latest.path == "tools/call/search_cases"
        detail = latest.detail if isinstance(latest.detail, dict) else {}
        assert detail["tool_name"] == "search_cases"
        assert detail["arg_keys"] == ["keyword", "page_size"]
        assert detail["channel"] == "mcp"
        assert detail["ok"] is True
        # 开发兼容模式（未携带令牌）没有连接绑定项目；个人令牌场景下由 T28 / T25 覆盖项目回显
        assert "project_id" in detail
        assert detail["secret_unmasked"] is False
        # 参数值（包括形似密钥的内容）绝不落库
        for row in rows[:2]:
            assert MCP_AUDIT_SECRET_MARKER not in json.dumps(row.detail, ensure_ascii=False, default=str)
    finally:
        await _purge_mcp_audit_rows(marker)


async def test_failed_tool_call_is_audited_with_error_code(mcp_client: httpx.AsyncClient) -> None:
    """T24（MCP-07）：失败的工具调用同样落审计，并记录错误码。"""
    try:
        await call_tool(mcp_client, "get_case_detail", {"case_id": 999999999}, request_id=112)
        rows = await _mcp_audit_rows(resource="mcp_tool")
        assert rows
        detail = rows[0].detail if isinstance(rows[0].detail, dict) else {}
        assert detail["tool_name"] == "get_case_detail"
        assert detail["ok"] is False
        assert detail["error_code"] == "NOT_FOUND"
        assert rows[0].success is False
    finally:
        await _purge_mcp_audit_rows("tools/call/get_case_detail")


async def test_mcp_case_delete_writes_rest_audit_with_token_and_channel(
    mcp_client: httpx.AsyncClient,
) -> None:
    """T25（MCP-07）：经 MCP 删除用例后，REST 层写操作审计记录项目、令牌与 mcp 调用通道。"""
    from test_rbac_and_onboarding import _login, _make_user

    suffix = uuid.uuid4().hex[:8]
    username = f"mcp_audit_user_{suffix}"
    code = f"MCP-AUDIT-{suffix.upper()}"
    async with open_bypass_session() as db:
        user = await _make_user(db, username, project_memberships=(("ask-bill-dev", "PROJECT_RUNNER"),))
        user_id = int(user.id)
        dev_id = int(await db.scalar(select(Project.id).where(Project.code == "ask-bill-dev")))
        await db.commit()
    transport = httpx.ASGITransport(app=app)
    case_id = token_id = None
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as api:
            _, headers = await _login(api, username)
            created_case = await api.post(
                "/cases",
                headers={**headers, "X-Project-Id": str(dev_id)},
                json={
                    "code": code,
                    "name": "MCP 审计用例",
                    "case_type": "SINGLE",
                    "priority": "P2",
                    "query": "订单 A2024001 的含税金额是多少？",
                    "expected_answer": "¥12,345.67",
                },
            )
            assert created_case.status_code in {200, 201}, created_case.text
            case_id = int(created_case.json()["id"])
            minted = await api.post(
                "/auth/tokens",
                headers=headers,
                json={
                    "name": "mcp-audit-pat",
                    "scopes": ["case:read", "case:update", "case:delete"],
                    "scope_type": "PROJECT",
                    "project_id": dev_id,
                    "expires_in_days": 30,
                },
            )
            assert minted.status_code == 201, minted.text
            token_id = int(minted.json()["id"])
            raw = minted.json()["token"]

            pat_headers = {**HEADERS, "Authorization": f"Bearer {raw}"}
            preview = await rpc(
                mcp_client,
                "tools/call",
                {"name": "manage_case", "arguments": {"action": "delete", "case_id": case_id}},
                request_id=113,
                headers=pat_headers,
            )
            preview_content = preview.json()["result"]["structuredContent"]
            assert preview_content["data"]["confirm_required"] is True
            confirmed = await rpc(
                mcp_client,
                "tools/call",
                {
                    "name": "manage_case",
                    "arguments": {
                        "action": "delete",
                        "case_id": case_id,
                        "confirm_token": preview_content["data"]["confirm_token"],
                    },
                },
                request_id=114,
                headers=pat_headers,
            )
            assert confirmed.json()["result"]["structuredContent"]["ok"] is True, confirmed.text

            async with open_bypass_session() as db:
                rows = (
                    await db.execute(
                        select(SysAuditLog)
                        .where(
                            SysAuditLog.resource == "case",
                            SysAuditLog.resource_id == str(case_id),
                        )
                        .order_by(SysAuditLog.id.desc())
                    )
                ).scalars().all()
            assert rows, "经 MCP 删除用例必须落 REST 层审计"
            delete_audit = rows[0]
            assert delete_audit.action == "case.write"
            assert delete_audit.method == "DELETE"
            assert int(delete_audit.project_id) == dev_id
            assert int(delete_audit.actor_id) == user_id
            detail = delete_audit.detail if isinstance(delete_audit.detail, dict) else {}
            assert detail["channel"] == "mcp"
            assert detail["token_id"] == token_id
    finally:
        async with open_bypass_session() as db:
            if case_id is not None:
                await db.execute(delete(SysAuditLog).where(SysAuditLog.resource_id == str(case_id)))
            await db.commit()
        await _revoke_user_pat({"token_id": token_id, "user_id": user_id})


async def _purge_test_user(user_id: int) -> None:
    """清理测试过程中创建的账号及其令牌、成员关系与审计行。"""
    async with open_bypass_session() as db:
        await db.execute(delete(SysApiToken).where(SysApiToken.user_id == user_id))
        await db.execute(delete(ProjectMember).where(ProjectMember.user_id == user_id))
        await db.execute(delete(sys_user_role).where(sys_user_role.c.user_id == user_id))
        await db.execute(delete(SysAuditLog).where(SysAuditLog.actor_id == user_id))
        await db.execute(delete(SysUser).where(SysUser.id == user_id))
        await db.commit()


async def test_external_channel_header_cannot_forge_mcp_channel() -> None:
    """T27（MCP-07）：外部请求伪造内部调用通道头无效，审计中的通道仍为 rest。"""
    from test_rbac_and_onboarding import _login, _make_user

    suffix = uuid.uuid4().hex[:8]
    username = f"mcp_channel_{suffix}"
    async with open_bypass_session() as db:
        user = await _make_user(db, username, project_memberships=(("ask-bill-dev", "PROJECT_RUNNER"),))
        user_id = int(user.id)
        dev_id = int(await db.scalar(select(Project.id).where(Project.code == "ask-bill-dev")))
        await db.commit()
    token_id = None
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as api:
            _, headers = await _login(api, username)
            minted = await api.post(
                "/auth/tokens",
                # 伪造「来自 MCP」的内部通道头
                headers={**headers, "X-Agent-Eval-Channel": "mcp"},
                json={
                    "name": "forged-channel",
                    "scopes": ["case:read"],
                    "scope_type": "PROJECT",
                    "project_id": dev_id,
                    "expires_in_days": 30,
                },
            )
            assert minted.status_code == 201, minted.text
            token_id = int(minted.json()["id"])
            async with open_bypass_session() as db:
                rows = (
                    await db.execute(
                        select(SysAuditLog)
                        .where(
                            SysAuditLog.action == "token.create",
                            SysAuditLog.actor_id == user_id,
                        )
                        .order_by(SysAuditLog.id.desc())
                    )
                ).scalars().all()
            channels = [
                (row.detail or {}).get("channel")
                for row in rows
                if isinstance(row.detail, dict) and "channel" in row.detail
            ]
            assert channels, "签发令牌必须落带调用通道的写操作审计"
            assert "mcp" not in channels, channels
            assert "rest" in channels, channels
    finally:
        async with open_bypass_session() as db:
            if token_id is not None:
                await db.execute(delete(SysApiToken).where(SysApiToken.id == token_id))
            await db.commit()
        await _purge_test_user(user_id)
