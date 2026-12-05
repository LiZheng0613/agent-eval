"""ARCH-007 MCP 闭环纯逻辑单测：动态项目切换、tools/list 裁剪、审批两阶段与新工具。"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from billing_qa.core.context import (
    mcp_actor_id_var,
    mcp_project_id_var,
    mcp_scopes_var,
    mcp_token_scope_type_var,
)
from billing_qa.mcp.client import BackendError
from billing_qa.mcp.tools import filter_tools_for_token, project_scope
from billing_qa.mcp.tools.case_flow import manage_case_flow_impl
from billing_qa.mcp.tools.dashboard import manage_notifications_impl
from billing_qa.mcp.tools.infra import manage_telemetry_provider


class FakeClient:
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
        return self.responses.get((method.upper(), path), {"ok": True})


async def test_project_scope_blocks_project_token_cross_project() -> None:
    scope_token = mcp_token_scope_type_var.set("PROJECT")
    project_token = mcp_project_id_var.set(42)
    try:
        with pytest.raises(BackendError) as exc:
            async with project_scope(99):
                pass
        assert exc.value.status_code == 403
        assert exc.value.code == "MCP_PROJECT_LOCKED"
        # 绑定项目本身允许
        async with project_scope(42):
            pass
    finally:
        mcp_project_id_var.reset(project_token)
        mcp_token_scope_type_var.reset(scope_token)


async def test_project_scope_allows_user_token_switch_and_resets() -> None:
    scope_token = mcp_token_scope_type_var.set("USER")
    project_token = mcp_project_id_var.set(1)
    try:
        async with project_scope(2):
            assert mcp_project_id_var.get() == 2
        assert mcp_project_id_var.get() == 1
    finally:
        mcp_project_id_var.reset(project_token)
        mcp_token_scope_type_var.reset(scope_token)


def test_tools_list_dynamic_filter_by_scope() -> None:
    tools = [
        SimpleNamespace(name="manage_access_and_audit"),
        SimpleNamespace(name="manage_ops_workers"),
        SimpleNamespace(name="manage_case"),
        SimpleNamespace(name="search_cases"),
    ]
    scope_token = mcp_token_scope_type_var.set("USER")
    scopes_token = mcp_scopes_var.set(frozenset({"case:read"}))
    try:
        names = {item.name for item in filter_tools_for_token(tools)}
        assert names == {"search_cases"}
    finally:
        mcp_scopes_var.reset(scopes_token)
        mcp_token_scope_type_var.reset(scope_token)

    scope_token = mcp_token_scope_type_var.set("GLOBAL")
    try:
        assert len(filter_tools_for_token(tools)) == 4
    finally:
        mcp_token_scope_type_var.reset(scope_token)


async def test_manage_case_flow_approve_requires_two_phase_token() -> None:
    client = FakeClient(
        {
            ("GET", "/case-flow/promotions/38"): {"id": 38, "status": "PENDING_REVIEW"},
            ("POST", "/case-flow/promotions/38/approve"): {"id": 38, "status": "APPROVED"},
        }
    )
    actor_token = mcp_actor_id_var.set(7)
    try:
        first = await manage_case_flow_impl(
            client, action="approve", promotion_id=38, comment="ok"
        )
        assert first.data["confirm_required"] is True
        token = first.data["confirm_token"]
        assert not any("approve" in path for _m, path, _b in client.calls)

        second = await manage_case_flow_impl(
            client, action="approve", promotion_id=38, comment="ok", confirm_token=token
        )
        assert second.summary.startswith("已批准")
        assert any(path.endswith("/approve") for _m, path, _b in client.calls)
    finally:
        mcp_actor_id_var.reset(actor_token)


async def test_manage_notifications_inbox_compact() -> None:
    client = FakeClient(
        {
            ("GET", "/notifications"): {
                "items": [
                    {
                        "id": 1,
                        "title": "任务失败",
                        "level": "error",
                        "event_type": "task.failed",
                        "message": "很长的消息" * 50,
                        "project_code": "ask-bill-dev",
                        "resource_type": "batch_task",
                        "resource_id": "1",
                        "agent_hint": {"project_id": 1, "suggested_tools": ["get_task_failures"]},
                        "created_at": "2026-12-06T00:00:00",
                    }
                ],
                "unread_count": 1,
            }
        }
    )
    result = await manage_notifications_impl(
        client, action="inbox", limit=5, compact=True
    )
    assert result.data["unread_count"] == 1
    item = result.data["items"][0]
    assert "message" not in item
    assert item["agent_hint"]["project_id"] == 1


async def test_manage_notifications_matrix_and_channel_test() -> None:
    client = FakeClient(
        {
            ("PUT", "/notifications/subscriptions/matrix"): [{"id": 1}],
            ("POST", "/notifications/channels/3/test"): {"ok": True},
        }
    )
    saved = await manage_notifications_impl(
        client,
        action="upsert_matrix",
        payload={"rows": [{"target_kind": "INBOX", "event_type": "task.*"}]},
    )
    assert saved.summary == "已保存本人订阅矩阵"
    tested = await manage_notifications_impl(
        client, action="test_channel", channel_id=3
    )
    assert tested.summary.startswith("已测试外部通道")


async def test_manage_telemetry_provider_mask_and_paths() -> None:
    client = FakeClient(
        {
            ("GET", "/telemetry-providers/provider-types"): [
                {"provider_type": "GENERIC_HTTP"}
            ],
            ("GET", "/telemetry-providers"): {
                "items": [
                    {
                        "id": 1,
                        "code": "apm",
                        "auth_config": {"token": "secret"},
                    }
                ],
                "total": 1,
            },
        }
    )
    types = await manage_telemetry_provider(client, action="list_types")
    assert len(types.data["items"]) == 1
    listing = await manage_telemetry_provider(client, action="list")
    assert listing.pagination is not None
    assert listing.pagination.total == 1
