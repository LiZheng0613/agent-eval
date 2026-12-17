"""R2-WP04 回归：MCP 权限并集、确认指纹、compact 契约、导出与 Resource 闭环。"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from test_arch007_mcp import ALL_TOOL_NAMES, FakeClient

from agent_eval.core.config import settings
from agent_eval.core.context import (
    mcp_actor_id_var,
    mcp_connection_project_var,
    mcp_project_id_var,
    mcp_scopes_var,
    mcp_token_scope_type_var,
)
from agent_eval.mcp.tools import (
    _GLOBAL_ONLY_TOOLS,
    _WRITE_TOOL_REQUIREMENTS,
    filter_tools_for_token,
    unmask_required,
)
from agent_eval.mcp.tools import admin as admin_tool
from agent_eval.mcp.tools import cases as cases_tool
from agent_eval.mcp.tools import executions as executions_tool
from agent_eval.mcp.tools import infra as infra_tool
from agent_eval.mcp.tools import tasks as tasks_tool


def _visible(scopes: set[str], *, scope_type: str = "USER") -> set[str]:
    tools = [SimpleNamespace(name=name) for name in ALL_TOOL_NAMES]
    scope_token = mcp_token_scope_type_var.set(scope_type)
    scopes_token = mcp_scopes_var.set(frozenset(scopes))
    try:
        return {str(tool.name) for tool in filter_tools_for_token(tools)}
    finally:
        mcp_scopes_var.reset(scopes_token)
        mcp_token_scope_type_var.reset(scope_token)


def test_a34_a35_a36_tool_visibility_unions_and_scope() -> None:
    # R2-A34：refresh_execution_telemetry 与后端 require_any 对齐
    assert set(_WRITE_TOOL_REQUIREMENTS["refresh_execution_telemetry"]) == {
        "execution:retry",
        "execution:annotate",
    }
    for scope in ("execution:retry", "execution:annotate"):
        assert "refresh_execution_telemetry" in _visible({scope}), scope
    assert "refresh_execution_telemetry" not in _visible({"execution:read"})

    # R2-A35：只读用户/角色 scope 同样可见 manage_access_and_audit
    assert set(_WRITE_TOOL_REQUIREMENTS["manage_access_and_audit"]) >= {
        "user:read",
        "role:read",
    }
    for scope in ("user:read", "role:read"):
        assert "manage_access_and_audit" in _visible({scope}, scope_type="GLOBAL")
    assert "manage_access_and_audit" not in _visible(
        {"dashboard:read"}, scope_type="GLOBAL"
    )

    # R2-A36：manage_maintenance 不再全局独占，PROJECT/USER 持权限即可见
    assert "manage_maintenance" not in _GLOBAL_ONLY_TOOLS
    for scope_type in ("PROJECT", "USER"):
        assert "manage_maintenance" in _visible(
            {"maintenance:read"}, scope_type=scope_type
        )
        assert "manage_maintenance" in _visible(
            {"maintenance:write"}, scope_type=scope_type
        )
        assert "manage_maintenance" not in _visible(
            {"task:read"}, scope_type=scope_type
        )


class _FakeMcp:
    def __init__(self) -> None:
        self.tools: dict[str, Any] = {}

    def tool(self, **kwargs: Any):
        def _decorator(fn: Any) -> Any:
            self.tools[str(kwargs.get("name"))] = fn
            return fn

        return _decorator


@pytest.mark.asyncio
async def test_a36_manage_maintenance_project_token_binds_project_scope() -> None:
    client = FakeClient({("GET", "/maintenance/retention"): {"execution": 30}})
    mcp = _FakeMcp()
    admin_tool.register(mcp, client)  # type: ignore[arg-type]
    tool = mcp.tools["manage_maintenance"]
    scope_token = mcp_token_scope_type_var.set("USER")
    connection_token = mcp_connection_project_var.set(None)
    project_token = mcp_project_id_var.set(None)
    try:
        # USER 未绑定项目时由 project_scope 强制 MCP_PROJECT_REQUIRED
        blocked = await tool(action="get_retention")
        structured = getattr(blocked, "structuredContent", None) or {}
        assert structured["error"]["code"] == "MCP_PROJECT_REQUIRED"
        assert client.calls == []

        mcp_project_id_var.set(7)
        result = await tool(action="get_retention")
        structured = getattr(result, "structuredContent", None) or {}
        assert structured["ok"] is True
        assert client.calls and client.calls[0][:2] == ("GET", "/maintenance/retention")
    finally:
        mcp_project_id_var.reset(project_token)
        mcp_connection_project_var.reset(connection_token)
        mcp_token_scope_type_var.reset(scope_token)


@pytest.mark.asyncio
async def test_a37_create_task_fingerprint_binds_full_payload() -> None:
    client = FakeClient({("POST", "/tasks"): {"id": 9, "total_cases": 0}})
    actor_token = mcp_actor_id_var.set(8801)
    base_kwargs: dict[str, Any] = {
        "name": "立即回归",
        "description": "original",
        "case_ids": [1],
        "concurrency": 3,
        "qps_limit": 5.0,
        "max_error_retries": 2,
        "enable_self_check": False,
    }
    try:
        first = await tasks_tool.create_task(client, **base_kwargs)
        assert first.data["confirm_required"] is True
        preview = first.data["preview"]
        for key in (
            "description",
            "concurrency",
            "qps_limit",
            "max_error_retries",
            "enable_self_check",
        ):
            assert preview[key] == base_kwargs[key], key
        assert client.calls == []

        tampered_kwargs = {
            **base_kwargs,
            "description": "changed",
            "concurrency": 99,
            "qps_limit": 100.0,
            "max_error_retries": 9,
            "enable_self_check": True,
        }
        tampered = await tasks_tool.create_task(
            client,
            **tampered_kwargs,
            confirm_token=first.data["confirm_token"],
        )
        assert tampered.data["confirm_required"] is True
        assert not any(call[0] == "POST" for call in client.calls)

        fresh = await tasks_tool.create_task(client, **base_kwargs)
        confirmed = await tasks_tool.create_task(
            client,
            **base_kwargs,
            confirm_token=fresh.data["confirm_token"],
        )
        assert confirmed.ok is True
        posts = [call for call in client.calls if call[0] == "POST"]
        assert len(posts) == 1
        body = posts[0][2]["json"]
        assert body["concurrency"] == 3
        assert body["description"] == "original"
        assert body["qps_limit"] == 5.0
        assert body["max_error_retries"] == 2
        assert body["enable_self_check"] is False
    finally:
        mcp_actor_id_var.reset(actor_token)


@pytest.mark.asyncio
async def test_a38_replace_variables_mask_false_requires_independent_unmask_confirm() -> None:
    assert unmask_required(False, "replace_variables") is True
    payload = {"variables": [{"key": "K", "value_plain": "TOPSECRET"}]}
    client = FakeClient(
        {
            ("PUT", "/environments/5/variables"): [
                {"key": "K", "value_plain": "TOPSECRET"}
            ]
        }
    )
    actor_token = mcp_actor_id_var.set(8802)
    try:
        first = await infra_tool.environment_variables_and_debug(
            client,
            action="replace_variables",
            env_id=5,
            payload=payload,
            mask_secrets=False,
        )
        assert first.data["confirm_required"] is True
        assert "明文" in first.summary
        assert first.data["preview"]["mask_secrets"] is False
        assert "TOPSECRET" not in json.dumps(first.data, ensure_ascii=False)
        assert not any(call[0] == "PUT" for call in client.calls)

        # 篡改 payload 不可复用确认票据
        tampered = await infra_tool.environment_variables_and_debug(
            client,
            action="replace_variables",
            env_id=5,
            payload={"variables": [{"key": "K", "value_plain": "OTHER"}]},
            mask_secrets=False,
            confirm_token=first.data["confirm_token"],
        )
        assert tampered.data["confirm_required"] is True
        assert not any(call[0] == "PUT" for call in client.calls)

        # 翻转 mask_secrets 也不可复用旧票据
        fresh_false = await infra_tool.environment_variables_and_debug(
            client,
            action="replace_variables",
            env_id=5,
            payload=payload,
            mask_secrets=False,
        )
        flipped = await infra_tool.environment_variables_and_debug(
            client,
            action="replace_variables",
            env_id=5,
            payload=payload,
            mask_secrets=True,
            confirm_token=fresh_false.data["confirm_token"],
        )
        assert flipped.data["confirm_required"] is True
        assert not any(call[0] == "PUT" for call in client.calls)

        # 风险确认后才返回明文
        again = await infra_tool.environment_variables_and_debug(
            client,
            action="replace_variables",
            env_id=5,
            payload=payload,
            mask_secrets=False,
        )
        executed = await infra_tool.environment_variables_and_debug(
            client,
            action="replace_variables",
            env_id=5,
            payload=payload,
            mask_secrets=False,
            confirm_token=again.data["confirm_token"],
        )
        assert executed.ok is True
        assert executed.data["variables"][0]["value_plain"] == "TOPSECRET"
        assert sum(1 for call in client.calls if call[0] == "PUT") == 1

        # mask_secrets=True 维持掩码与原有覆盖确认
        client.calls.clear()
        masked_preview = await infra_tool.environment_variables_and_debug(
            client,
            action="replace_variables",
            env_id=5,
            payload=payload,
            mask_secrets=True,
        )
        assert masked_preview.data["confirm_required"] is True
        assert not any(call[0] == "PUT" for call in client.calls)
        masked = await infra_tool.environment_variables_and_debug(
            client,
            action="replace_variables",
            env_id=5,
            payload=payload,
            mask_secrets=True,
            confirm_token=masked_preview.data["confirm_token"],
        )
        assert masked.ok is True
        assert masked.data["variables"][0]["value_plain"] == "******"
    finally:
        mcp_actor_id_var.reset(actor_token)


@pytest.mark.asyncio
async def test_a40_compact_execution_fields_align_real_schema() -> None:
    item = {
        "id": 11,
        "task_id": 7,
        "case_id": 3,
        "case_code": "C-3",
        "status": "FAIL",
        "pass_flag": False,
        "total_score": 42.0,
        "turns_used": 2,
        "latency_ms": 123.4,
        "started_at": "2026-12-17T10:00:00",
        "finished_at": "2026-12-17T10:00:01",
        "error_kind": "BUSINESS",
        "error_message": "boom",
        "termination_status": "COMPLETED",
    }
    client = FakeClient(
        {
            ("GET", "/executions"): {"items": [item], "total": 1},
            ("GET", "/executions/11"): item,
        }
    )
    listed = await executions_tool.list_executions(client, task_id=7, compact=True)
    compact_item = listed.data["items"][0]
    assert compact_item["latency_ms"] == 123.4
    assert compact_item["started_at"] == "2026-12-17T10:00:00"
    assert compact_item["finished_at"] == "2026-12-17T10:00:01"
    assert compact_item["error_kind"] == "BUSINESS"
    assert compact_item["termination_status"] == "COMPLETED"
    assert compact_item["error_message"] == "boom"
    assert "duration_ms" not in compact_item
    assert "created_at" not in compact_item

    trace = await executions_tool.execution_trace(client, execution_id=11, compact=True)
    compact_exec = trace.data["execution"]
    assert compact_exec["latency_ms"] == 123.4
    assert compact_exec["error_message"] == "boom"
    assert compact_exec["error_kind"] == "BUSINESS"
    assert compact_exec["termination_status"] == "COMPLETED"
    assert "duration_ms" not in compact_exec
    assert "failure_reason" not in compact_exec


class _TicketClient(FakeClient):
    async def download_ticket(self) -> dict[str, Any]:
        return {"ticket": "ticket-123", "expires_in": 60}

    async def export_preflight(self, target: str, target_id: int) -> dict[str, Any]:
        return {"ok": True, "target": target, "target_id": target_id}


@pytest.mark.asyncio
async def test_a42_task_export_info_defaults_and_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "mcp_download_base_url", "http://backend:8000")
    client = _TicketClient()

    xlsx = await executions_tool.task_export_info(client, task_id=7, format="xlsx")
    assert xlsx.ok is True
    assert ".xlsx" in xlsx.summary
    assert "xlsx.xlsx" not in xlsx.summary
    assert xlsx.data["compress"] == "none"

    default_jsonl = await executions_tool.task_export_info(client, task_id=7)
    assert default_jsonl.ok is True
    assert ".jsonl" in default_jsonl.summary
    assert "jsonl.jsonl" not in default_jsonl.summary
    assert "compress=none" in (default_jsonl.web_url or "")

    gzip_jsonl = await executions_tool.task_export_info(
        client, task_id=7, format="jsonl", compress="gzip"
    )
    assert ".jsonl.gz" in gzip_jsonl.summary
    assert "jsonl.jsonl.gz" not in gzip_jsonl.summary
    assert "compress=gzip" in (gzip_jsonl.web_url or "")


@pytest.mark.asyncio
async def test_a47_manage_case_governance_rollback_passes_revisions_limit() -> None:
    client = FakeClient(
        {
            ("GET", "/cases/1/revisions"): [{"version": 2}, {"version": 1}],
            ("POST", "/cases/1/rollback"): {"id": 1, "current_version": 3},
        }
    )
    actor_token = mcp_actor_id_var.set(8803)
    try:
        first = await cases_tool.case_governance(
            client,
            action="rollback",
            case_id=1,
            payload={"version": 1},
        )
        assert first.data["confirm_required"] is True
        revision_calls = [
            call
            for call in client.calls
            if call[0] == "GET" and call[1] == "/cases/1/revisions"
        ]
        assert revision_calls
        assert revision_calls[0][2]["params"] == {"limit": 10}
        executed = await cases_tool.case_governance(
            client,
            action="rollback",
            case_id=1,
            payload={"version": 1},
            confirm_token=first.data["confirm_token"],
        )
        assert executed.ok is True
        assert ("POST", "/cases/1/rollback") in {
            (call[0], call[1]) for call in client.calls
        }
    finally:
        mcp_actor_id_var.reset(actor_token)


class _FakeResourceMcp:
    def __init__(self) -> None:
        self.resources: dict[str, Any] = {}
        self.templates: dict[str, Any] = {}

    def resource(self, uri: str, **kwargs: Any):
        def _decorator(fn: Any) -> Any:
            target = self.templates if "{" in uri else self.resources
            target[uri] = fn
            return fn

        return _decorator


def _emitted_resource_uris() -> set[str]:
    tools_dir = Path(executions_tool.__file__).resolve().parent
    uris: set[str] = set()

    class _Visitor(ast.NodeVisitor):
        def visit_JoinedStr(self, node: ast.JoinedStr) -> None:
            text = ""
            for value in node.values:
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    text += value.value
                else:
                    text += "{placeholder}"
            if text.startswith("agent-eval://"):
                uris.add(text)
            # 不再下钻 f-string 片段，避免把拼接子串误判为独立 URI。

        def visit_Constant(self, node: ast.Constant) -> None:
            if isinstance(node.value, str) and node.value.startswith("agent-eval://"):
                uris.add(node.value)

    for path in tools_dir.glob("*.py"):
        _Visitor().visit(ast.parse(path.read_text(encoding="utf-8")))
    return uris


@pytest.mark.asyncio
async def test_a41_d12_resource_template_registration_and_traversal() -> None:
    from agent_eval.mcp.resources import register_resources

    client = FakeClient(
        {
            ("GET", "/tasks/1/failure-summary"): {
                "task_id": 1,
                "total": 2,
                "failed": 1,
                "pass_rate": 50.0,
                "top_failed_cases": [{"case_id": 1}],
            }
        }
    )
    fake = _FakeResourceMcp()
    register_resources(fake, client)  # type: ignore[arg-type]

    # R2-A41：failure-summary 模板已注册且可解析
    assert "agent-eval://tasks/{task_id}/failure-summary" in fake.templates

    # 遍历所有工具源码中发出的 Resource Link，必须能匹配已注册静态资源或模板
    import re

    def _to_regex(uri: str) -> re.Pattern[str]:
        parts = re.split(r"\{[^}]+\}", uri)
        return re.compile("^" + "[^/]+".join(re.escape(part) for part in parts) + "$")

    template_regexes = [_to_regex(uri) for uri in fake.templates]
    concrete_regexes = [_to_regex(uri) for uri in fake.resources]
    emitted = _emitted_resource_uris()
    assert emitted
    for raw in emitted:
        sample = re.sub(r"\{[^}]+\}", "1", raw)
        assert any(regex.match(sample) for regex in (*concrete_regexes, *template_regexes)), raw

    # R2-D12：未绑定项目的 GLOBAL PAT 读取项目级 Resource 必须返回 MCP_PROJECT_REQUIRED
    scope_token = mcp_token_scope_type_var.set("GLOBAL")
    project_token = mcp_project_id_var.set(None)
    connection_token = mcp_connection_project_var.set(None)
    try:
        blocked = json.loads(await fake.resources["agent-eval://environments"]())
        assert blocked["ok"] is False
        assert blocked["error"]["code"] == "MCP_PROJECT_REQUIRED"
        assert "X-Project-Id" in (blocked["error"].get("hint") or "")
        assert client.calls == []

        # 用户级自服务资源不受项目绑定约束
        mine = json.loads(await fake.resources["agent-eval://me/projects"]())
        assert mine["ok"] is True

        # 绑定项目后项目级资源可正常读取（含 failure-summary 模板）
        mcp_project_id_var.set(1)
        summary = json.loads(
            await fake.templates["agent-eval://tasks/{task_id}/failure-summary"]("1")
        )
        assert summary["ok"] is True
        assert summary["data"]["failed"] == 1
    finally:
        mcp_connection_project_var.reset(connection_token)
        mcp_project_id_var.reset(project_token)
        mcp_token_scope_type_var.reset(scope_token)
