"""ARCH-007 MCP 闭环纯逻辑单测：动态项目切换、tools/list 裁剪、审批两阶段与新工具。"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from agent_eval.core.context import (
    mcp_actor_id_var,
    mcp_project_id_var,
    mcp_scopes_var,
    mcp_token_scope_type_var,
)
from agent_eval.mcp.client import BackendError
from agent_eval.mcp.tools import filter_tools_for_token, project_scope
from agent_eval.mcp.tools.dashboard import manage_notifications_impl
from agent_eval.mcp.tools.infra import manage_telemetry_provider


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
    from agent_eval.mcp.tools.approvals import manage_approvals_impl

    client = FakeClient(
        {
            ("GET", "/approvals/38"): {
                "id": 38,
                "status": "PENDING",
                "kind": "CASE_PROMOTION",
            },
            ("POST", "/approvals/38/approve"): {"id": 38, "status": "APPROVED"},
        }
    )
    actor_token = mcp_actor_id_var.set(7)
    try:
        first = await manage_approvals_impl(
            client, action="approve", approval_id=38, comment="ok"
        )
        assert first.data["confirm_required"] is True
        token = first.data["confirm_token"]
        assert not any("approve" in path for _m, path, _b in client.calls)

        second = await manage_approvals_impl(
            client,
            action="approve",
            approval_id=38,
            comment="ok",
            confirm_token=token,
        )
        assert second.summary.startswith("已审批通过")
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


# --------------------------------------------------------------------------- #
# ARCH-007 审查缺陷防回归（P0-01 / P1-01 / P2-01 / P2-09 / P2-10）
# --------------------------------------------------------------------------- #
async def test_confirm_token_binds_project_code_for_approve_and_abort() -> None:
    from agent_eval.mcp.confirm import confirm_fingerprint
    from agent_eval.mcp.tools.approvals import manage_approvals_impl
    from agent_eval.mcp.tools.tasks import control_task

    client = FakeClient(
        {
            ("GET", "/approvals/38"): {
                "id": 38,
                "status": "PENDING",
                "kind": "CASE_PROMOTION",
            },
            ("GET", "/tasks/9"): {"id": 9, "status": "RUNNING"},
        }
    )
    scope_token = mcp_token_scope_type_var.set("USER")
    actor_token = mcp_actor_id_var.set(7)
    try:
        async with project_scope(project_code="proj-a"):
            first = await manage_approvals_impl(
                client, action="approve", approval_id=38, comment="ok"
            )
        token = first.data["confirm_token"]
        assert first.data["confirm_required"] is True
        async with project_scope(project_code="proj-b"):
            replay = await manage_approvals_impl(
                client,
                action="approve",
                approval_id=38,
                comment="ok",
                confirm_token=token,
            )
        assert replay.data["confirm_required"] is True
        assert not any(path.endswith("/approve") for _m, path, _b in client.calls)

        async with project_scope(project_code="proj-a"):
            abort_first = await control_task(client, task_id=9, action="abort")
        abort_token = abort_first.data["confirm_token"]
        async with project_scope(project_code="proj-b"):
            abort_replay = await control_task(
                client, task_id=9, action="abort", confirm_token=abort_token
            )
        assert abort_replay.data["confirm_required"] is True
        assert not any(path.endswith("/abort") for _m, path, _b in client.calls)

        # 同一项目下 project_code 的指纹稳定，跨项目必然不同。
        async with project_scope(project_code="proj-a"):
            fp_a = confirm_fingerprint(tool_name="x", action="y", params={})
        async with project_scope(project_code="proj-b"):
            fp_b = confirm_fingerprint(tool_name="x", action="y", params={})
        assert fp_a != fp_b
    finally:
        mcp_actor_id_var.reset(actor_token)
        mcp_token_scope_type_var.reset(scope_token)


async def test_global_token_tools_list_filtered_by_scopes() -> None:
    tools = [
        SimpleNamespace(name="manage_access_and_audit"),
        SimpleNamespace(name="manage_ops_workers"),
        SimpleNamespace(name="manage_case"),
        SimpleNamespace(name="search_cases"),
    ]
    scope_token = mcp_token_scope_type_var.set("GLOBAL")
    scopes_token = mcp_scopes_var.set(frozenset({"dashboard:read"}))
    try:
        names = {item.name for item in filter_tools_for_token(tools)}
        assert "manage_access_and_audit" not in names
        assert "manage_ops_workers" not in names
        assert "search_cases" in names
    finally:
        mcp_scopes_var.reset(scopes_token)
        mcp_token_scope_type_var.reset(scope_token)


def test_manage_approvals_hidden_from_dashboard_only_token() -> None:
    tools = [SimpleNamespace(name="manage_approvals")]
    scope_token = mcp_token_scope_type_var.set("USER")
    read_token = mcp_scopes_var.set(frozenset({"dashboard:read"}))
    try:
        assert filter_tools_for_token(tools) == []
    finally:
        mcp_scopes_var.reset(read_token)
    approve_token = mcp_scopes_var.set(
        frozenset({"case_flow:promote_approve"})
    )
    try:
        assert [item.name for item in filter_tools_for_token(tools)] == [
            "manage_approvals"
        ]
    finally:
        mcp_scopes_var.reset(approve_token)
        mcp_token_scope_type_var.reset(scope_token)


async def test_readonly_notification_scope_can_inbox_and_mark_read() -> None:
    from agent_eval.core.context import mcp_scopes_var

    client = FakeClient(
        {
            ("GET", "/notifications"): {"items": [], "unread_count": 0},
            ("POST", "/notifications/5/read"): {"ok": True, "unread_count": 0},
        }
    )
    tools = [SimpleNamespace(name="manage_notifications")]
    scope_token = mcp_token_scope_type_var.set("USER")
    scopes_token = mcp_scopes_var.set(frozenset({"notification:read"}))
    try:
        assert [item.name for item in filter_tools_for_token(tools)] == [
            "manage_notifications"
        ]
        inbox = await manage_notifications_impl(client, action="inbox")
        assert inbox.data["unread_count"] == 0
        marked = await manage_notifications_impl(
            client, action="mark_read", delivery_id=5
        )
        assert marked.summary == "已标记通知 #5 已读"
        with pytest.raises(BackendError) as exc:
            await manage_notifications_impl(
                client,
                action="upsert_matrix",
                payload={"rows": [], "replace": True},
            )
        assert exc.value.status_code == 403
    finally:
        mcp_scopes_var.reset(scopes_token)
        mcp_token_scope_type_var.reset(scope_token)


async def test_manage_environment_l2_actions_route_to_real_endpoints() -> None:
    client = FakeClient(
        {
            ("GET", "/environments/5/usage"): {"case_count": 1},
            ("POST", "/environments/clone-template"): {"id": 6, "code": "ENV-6"},
            ("PUT", "/environments/5"): {"id": 5, "code": "ENV-5"},
            ("POST", "/environments/5/sync-protocol"): {"id": 5, "code": "ENV-5"},
        }
    )
    from agent_eval.mcp.tools.infra import manage_environment

    assert (await manage_environment(client, action="impact", env_id=5)).data["impact"]
    assert (await manage_environment(
        client, action="fork", env_id=5, payload={"code": "ENV-6", "name": "环境 6"}
    )).data["environment"]["id"] == 6
    await manage_environment(client, action="publish_to_domain", env_id=5)
    await manage_environment(
        client, action="sync", env_id=5, payload={"template_id": 4}
    )
    called = {(method, path) for method, path, _body in client.calls}
    assert ("GET", "/environments/5/usage") in called
    assert ("POST", "/environments/clone-template") in called
    assert ("PUT", "/environments/5") in called
    assert ("POST", "/environments/5/sync-protocol") in called


async def test_manage_environment_fork_requires_code_and_name() -> None:
    """N-05：fork 缺 code/name 时在工具入口友好报错，而不是透传后端 422。"""
    client = FakeClient()
    from agent_eval.mcp.tools.infra import manage_environment

    with pytest.raises(BackendError) as no_code:
        await manage_environment(client, action="fork", env_id=5, payload={"name": "x"})
    assert no_code.value.status_code == 422
    assert "code" in no_code.value.message

    with pytest.raises(BackendError) as no_name:
        await manage_environment(client, action="fork", env_id=5, payload={"code": "ENV-9"})
    assert no_name.value.status_code == 422
    assert "name" in no_name.value.message
    # 参数缺失时不应向后端发起任何请求。
    assert client.calls == []


async def test_user_pat_get_my_context_allows_workspaces_my_and_blocks_domains() -> None:
    """真实 InternalBackendClient + USER PAT：自服务端点放行，管理端点仍 403。"""
    import httpx

    from agent_eval.core.config import settings
    from agent_eval.core.context import mcp_token_var
    from agent_eval.main import app
    from agent_eval.mcp.client import InternalBackendClient

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test/api/v1"
        ) as http:
            login = await http.post(
                "/auth/login",
                json={
                    "username": settings.admin_username,
                    "password": settings.admin_password,
                },
            )
            assert login.status_code == 200, login.text
            headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
            created = await http.post(
                "/auth/tokens",
                headers=headers,
                json={
                    "name": "arch007-self-service",
                    "scopes": ["notification:read", "case:read"],
                    "scope_type": "USER",
                },
            )
            assert created.status_code == 201, created.text
            raw = created.json()["token"]
            token_id = created.json()["id"]
        try:
            client = InternalBackendClient(app)
            token_token = mcp_token_var.set(raw)
            scope_token = mcp_token_scope_type_var.set("USER")
            try:
                from agent_eval.mcp.tools.dashboard import get_my_context

                context = await get_my_context(client)
                assert isinstance(context.data["projects"], list)
                assert context.data["projects"]
                assert context.data["user"]["username"] == settings.admin_username
                # MY-BUG-01：必须解包 /workspaces/my 的 {"domain": ...} 包装层，
                # 每个项目的 domain_id / domain_code 都应对齐真实业务域。
                from sqlalchemy import select

                from agent_eval.db.session import open_bypass_session
                from agent_eval.models.workspace import AgentDomain, Project

                async with open_bypass_session() as db:
                    real = {
                        int(project.id): (int(domain.id), domain.code)
                        for project, domain in (
                            await db.execute(
                                select(Project, AgentDomain).join(
                                    AgentDomain, AgentDomain.id == Project.domain_id
                                )
                            )
                        ).all()
                    }
                for item in context.data["projects"]:
                    expected = real.get(int(item["id"]))
                    assert expected is not None
                    assert item["domain_id"] is not None
                    assert item["domain_id"] == expected[0]
                    assert item["domain_code"] is not None
                    assert item["domain_code"] == expected[1]
                with pytest.raises(BackendError) as exc:
                    await client.request_json("GET", "/workspaces/domains")
                assert exc.value.status_code == 403
                assert exc.value.code == "MCP_PLATFORM_FORBIDDEN"
            finally:
                mcp_token_scope_type_var.reset(scope_token)
                mcp_token_var.reset(token_token)
                await client.aclose()
        finally:
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test/api/v1"
            ) as http:
                await http.delete(f"/auth/tokens/{token_id}", headers=headers)


async def test_get_my_context_unpacks_nested_domain_wrapper_and_flat_fallback() -> None:
    """MY-BUG-01：兼容 ``{"domain": {...}}`` 包装与历史扁平 / 缺 id 回退。"""
    client = FakeClient(
        {
            ("GET", "/auth/me"): {"username": "alice"},
            ("GET", "/workspaces/my"): {
                "domains": [
                    {
                        "domain": {"id": 7, "code": "dom-x"},
                        "projects": [
                            {
                                "id": 11,
                                "code": "p1",
                                "name": "P1",
                                "stage": "DEV",
                                "role": "PROJECT_OWNER",
                                "domain_id": 7,
                            }
                        ],
                    },
                    {
                        "id": 8,
                        "code": "flat-dom",
                        "projects": [
                            {
                                "id": 12,
                                "code": "p2",
                                "name": "P2",
                                "stage": "QA",
                            }
                        ],
                    },
                    {
                        # 包装层缺 id：回退项目自身 domain_id，但仍保留域编码。
                        "domain": {"code": "no-id"},
                        "projects": [
                            {
                                "id": 13,
                                "code": "p3",
                                "name": "P3",
                                "stage": "DEV",
                                "domain_id": 9,
                            }
                        ],
                    },
                ]
            },
        }
    )
    from agent_eval.mcp.tools.dashboard import get_my_context

    result = await get_my_context(client)
    projects = {item["id"]: item for item in result.data["projects"]}
    assert projects[11]["domain_id"] == 7
    assert projects[11]["domain_code"] == "dom-x"
    assert projects[12]["domain_id"] == 8
    assert projects[12]["domain_code"] == "flat-dom"
    assert projects[13]["domain_id"] == 9
    assert projects[13]["domain_code"] == "no-id"

