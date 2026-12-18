"""ARCH-007 MCP 闭环纯逻辑单测：动态项目切换、tools/list 裁剪、审批两阶段与新工具。"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from agent_eval.core.context import (
    mcp_actor_id_var,
    mcp_allowed_projects_var,
    mcp_effective_project_var,
    mcp_project_id_var,
    mcp_scopes_var,
    mcp_token_scope_type_var,
)
from agent_eval.mcp.client import BackendError
from agent_eval.mcp.tools import filter_tools_for_token, project_scope
from agent_eval.mcp.tools.dashboard import manage_notifications_impl
from agent_eval.mcp.tools.infra import manage_telemetry_provider
from agent_eval.models.user import sys_user_role
from agent_eval.models.workspace import Project, ProjectMember

#: 与 mcp/server.py 注册的全部 42 个工具名保持一致（可见性回归用）
ALL_TOOL_NAMES = frozenset(
    {
        "get_dashboard_overview", "compare_environments", "get_fact_stats", "get_my_context",
        "manage_notifications", "list_notifications", "search_cases", "get_case_detail", "manage_case",
        "manage_case_governance", "manage_approvals", "get_case_revisions", "get_case_trend_and_compare",
        "debug_case_sandbox", "import_or_export_cases", "list_tasks", "create_task", "get_task_progress",
        "get_task_failures", "control_task", "update_task_config", "manage_case_flow",
        "refresh_execution_telemetry", "list_executions", "get_execution_trace", "get_execution_raw_excerpt",
        "annotate_execution", "export_results", "get_task_failure_summary", "get_task_export_info",
        "manage_environment", "manage_environment_variables_and_debug", "manage_model", "manage_prompt",
        "manage_telemetry_provider", "manage_caliber", "manage_candidate", "manage_capability_and_datasource",
        "manage_grader", "manage_maintenance", "manage_access_and_audit", "manage_ops_workers",
    }
)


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
    """T05/T06：USER 令牌「有头即强锁」——连接头绑定项目后禁止参数切换，一致时放行。"""
    scope_token = mcp_token_scope_type_var.set("USER")
    project_token = mcp_project_id_var.set(1)
    try:
        with pytest.raises(BackendError) as exc:
            async with project_scope(2):
                pass
        assert exc.value.status_code == 403
        assert exc.value.code == "MCP_PROJECT_LOCKED"
        with pytest.raises(BackendError) as exc_code:
            async with project_scope(project_code="ask-bill-qa"):
                pass
        assert exc_code.value.code == "MCP_PROJECT_LOCKED"
        # 与连接绑定项目一致：放行，且生效项目即绑定项目
        async with project_scope(1):
            assert mcp_project_id_var.get() == 1
            assert mcp_effective_project_var.get() == 1
        # 未传参数：沿用连接绑定项目
        async with project_scope():
            assert mcp_effective_project_var.get() == 1
        assert mcp_project_id_var.get() == 1
        assert mcp_effective_project_var.get() is None
    finally:
        mcp_project_id_var.reset(project_token)
        mcp_token_scope_type_var.reset(scope_token)


async def test_project_scope_user_token_without_connection_project_requires_explicit_param() -> None:
    """USER 令牌「无头禁回退且必填项目」——未绑定连接项目时必须显式传参，且不得越出白名单。"""
    scope_token = mcp_token_scope_type_var.set("USER")
    project_token = mcp_project_id_var.set(None)
    allowed_token = mcp_allowed_projects_var.set(frozenset({1, 2}))
    try:
        with pytest.raises(BackendError) as exc:
            async with project_scope():
                pass
        assert exc.value.status_code == 400
        assert exc.value.code == "MCP_PROJECT_REQUIRED"
        # 显式传入白名单内项目：单次调用生效，退出即复位
        async with project_scope(2):
            assert mcp_project_id_var.get() == 2
            assert mcp_effective_project_var.get() == 2
        assert mcp_project_id_var.get() is None
        assert mcp_effective_project_var.get() is None
        # 白名单外项目：拒绝
        with pytest.raises(BackendError) as exc_denied:
            async with project_scope(99):
                pass
        assert exc_denied.value.status_code == 403
        assert exc_denied.value.code == "MCP_PROJECT_LOCKED"
    finally:
        mcp_allowed_projects_var.reset(allowed_token)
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
        # A4-06：tools/list 按读权限 scope 精确裁剪，search_cases 需要 case:read。
        assert "search_cases" not in names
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
    # MCP-03：发布为业务域共享模板必须两阶段确认——首次只返回引用影响面预览
    publish_preview = await manage_environment(client, action="publish_to_domain", env_id=5)
    assert publish_preview.data["confirm_required"] is True
    assert "PUT" not in {method for method, _path, _body in client.calls}
    assert (
        await manage_environment(
            client,
            action="publish_to_domain",
            env_id=5,
            confirm_token=publish_preview.data["confirm_token"],
        )
    ).ok is True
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
            from sqlalchemy import select

            from agent_eval.db.session import open_bypass_session
            from agent_eval.models.workspace import Project

            async with open_bypass_session() as db:
                # MCP-09：新签发的 USER 令牌必须声明非空白名单与有效期
                first_project = int(
                    await db.scalar(
                        select(Project.id).where(Project.code == "ask-bill-dev")
                    )
                )
            created = await http.post(
                "/auth/tokens",
                headers=headers,
                json={
                    "name": "arch007-self-service",
                    "scopes": ["notification:read", "case:read"],
                    "scope_type": "USER",
                    "allowed_project_ids": [first_project],
                    "expires_in_days": 30,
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


# --------------------------------------------------------------------------- #
# MCP-01 / MCP-03 / MCP-06：Wave 1 回归（审计报告 T13 / T17 / T19-T22）
# --------------------------------------------------------------------------- #


async def test_approvable_scope_intersects_token_project_scope(monkeypatch) -> None:
    """T13（MCP-01）：_approvable_scope 只返回令牌范围（白名单 / 请求级绑定项目）内的项目。"""
    from types import SimpleNamespace

    import agent_eval.services.approvals.service as approvals_service
    from agent_eval.core.context import CurrentUser

    project_a, project_b, project_c = 101, 202, 303

    class _Rows:
        def __init__(self, rows: list[int]) -> None:
            self._rows = rows

        def scalars(self) -> _Rows:
            return self

        def all(self) -> list[int]:
            return list(self._rows)

    class _MembershipDb:
        """用户同时直属 A / B / C 三个项目，且在任何项目都持有审批权限。"""

        async def execute(self, stmt: Any, *args: Any, **kwargs: Any) -> _Rows:
            compiled = str(stmt)
            if "project_member" in compiled:
                return _Rows([project_a, project_b, project_c])
            return _Rows([])

        async def get(self, model: Any, primary_key: int) -> Any:
            return SimpleNamespace(id=primary_key, is_active=True)

    async def _every_project_can_review(
        db: Any, user: Any, project: Any, **kwargs: Any
    ) -> tuple[frozenset[str], bool]:
        return (
            frozenset({"case_flow:promote_approve", "env:manage_shared", "project:members:manage"}),
            False,
        )

    monkeypatch.setattr(
        approvals_service, "compute_project_permissions", _every_project_can_review
    )
    base: dict[str, Any] = dict(
        id=7,
        username="scope-user",
        display_name="scope-user",
        roles=frozenset(),
        permissions=frozenset(),
        is_admin=False,
        token_scopes=frozenset({"case_flow:promote_approve"}),
        is_pat=True,
    )
    service = approvals_service.ApprovalService()

    whitelisted = CurrentUser(
        project_id=None, allowed_project_ids=frozenset({project_a, project_c}), **base
    )
    scope = await service._approvable_scope(_MembershipDb(), whitelisted)
    for key in ("case_projects", "env_projects", "member_projects"):
        assert scope[key] == {project_a, project_c}, key

    # 请求已绑定项目 A 的 USER 令牌（白名单含 A / C）：只剩绑定项目
    bound = CurrentUser(
        project_id=project_a, allowed_project_ids=frozenset({project_a, project_c}), **base
    )
    scope_bound = await service._approvable_scope(_MembershipDb(), bound)
    assert scope_bound["case_projects"] == {project_a}
    assert scope_bound["env_projects"] == {project_a}
    assert scope_bound["member_projects"] == {project_a}

    # 锁定项目 A 的 PROJECT 令牌
    locked = CurrentUser(project_id=project_a, **base)
    scope_locked = await service._approvable_scope(_MembershipDb(), locked)
    assert scope_locked["case_projects"] == {project_a}


async def test_confirm_result_carries_target_project() -> None:
    """T17（MCP-06）：二次确认返回的 summary 与 data.target_project 包含本次调用的目标项目。"""
    from sqlalchemy import select

    from agent_eval.core.context import mcp_last_effective_project_var
    from agent_eval.db.session import open_bypass_session
    from agent_eval.mcp.confirm import issue_confirm_token
    from agent_eval.models.workspace import Project

    async with open_bypass_session() as db:
        project_id, project_code = (
            await db.execute(select(Project.id, Project.code).where(Project.code == "ask-bill-dev"))
        ).first()
    effective = mcp_last_effective_project_var.set(int(project_id))
    try:
        issued = await issue_confirm_token(
            tool_name="control_task",
            action="abort",
            params={"task_id": 5},
            preview={"id": 5},
            summary="终止任务 5（在途用例将被取消，不可撤销）",
        )
    finally:
        mcp_last_effective_project_var.reset(effective)
    assert issued.data["confirm_required"] is True
    assert issued.data["target_project"]["id"] == int(project_id)
    assert issued.data["target_project"]["code"] == project_code
    assert issued.project == issued.data["target_project"]
    assert issued.summary.startswith("[项目: ")
    assert f"({project_code})" in issued.summary
    assert "终止任务 5" in issued.summary

    # 未解析出生效项目（平台级调用）：不添加项目前缀，target_project 为空
    none_effective = mcp_last_effective_project_var.set(None)
    try:
        platform_call = await issue_confirm_token(
            tool_name="manage_ops_workers",
            action="drain_old",
            params={"action": "drain_old"},
            preview={},
            summary="软排空所有旧版本 Worker",
        )
    finally:
        mcp_last_effective_project_var.reset(none_effective)
    assert not platform_call.summary.startswith("[项目: ")
    assert platform_call.data["target_project"] is None


async def test_manage_case_delete_requires_confirmation() -> None:
    """T19（MCP-03）：删除用例首次调用不发出 DELETE，携带 confirm_token 后才执行。"""
    from agent_eval.mcp.tools.cases import manage_case

    client = FakeClient({("GET", "/cases/77"): {"id": 77, "code": "C-77"}})
    first = await manage_case(client, action="delete", case_id=77)
    assert first.data["confirm_required"] is True
    assert not any(method == "DELETE" for method, _path, _body in client.calls)

    second = await manage_case(
        client, action="delete", case_id=77, confirm_token=first.data["confirm_token"]
    )
    assert second.ok is True
    assert ("DELETE", "/cases/77") in {(m, p) for m, p, _b in client.calls}

    # 普通单条编辑保持免确认
    client.calls.clear()
    await manage_case(client, action="update", case_id=77, payload={"name": "改名"})
    assert [(m, p) for m, p, _b in client.calls] == [("PUT", "/cases/77")]


async def test_formal_import_requires_confirmation_but_dry_run_does_not() -> None:
    """T20（MCP-03）：正式导入必须两阶段确认，dry_run 预演不需要。"""
    from agent_eval.mcp.tools.cases import import_or_export_cases

    class _ImportClient(FakeClient):
        def __init__(self) -> None:
            super().__init__()
            self.uploads = 0

        async def request_json(self, method, path, **kwargs):
            # 字段目录必须是列表；其余请求返回通用成功体
            return [] if path == "/cases/fields" else {"ok": True}

        async def request_multipart(self, method, path, *, files, params=None, timeout=None):
            self.uploads += 1
            self.calls.append((method.upper(), path, {"params": params}))
            return {"created": 1, "updated": 0, "skipped": 0, "failed": 0}

    client = _ImportClient()
    payload = {"items": [{"code": "IMP-1", "name": "导入", "case_type": "SINGLE"}]}

    dry_run = await import_or_export_cases(
        client, action="import", cases_payload=payload, dry_run=True
    )
    assert dry_run.ok is True and "confirm_required" not in (dry_run.data or {})
    assert client.uploads == 1

    preview = await import_or_export_cases(client, action="import", cases_payload=payload)
    assert preview.data["confirm_required"] is True
    assert preview.data["preview"]["record_count"] == 1
    assert client.uploads == 1, "正式导入未确认前不得上传"

    confirmed = await import_or_export_cases(
        client,
        action="import",
        cases_payload=payload,
        confirm_token=preview.data["confirm_token"],
    )
    assert confirmed.ok is True
    assert client.uploads == 2


async def test_create_immediate_task_requires_confirmation() -> None:
    """T21（MCP-03）：立即执行的任务首次调用不创建，携带 confirm_token 后才创建。"""
    from agent_eval.mcp.tools.tasks import create_task

    client = FakeClient({("POST", "/tasks"): {"id": 9, "total_cases": 0}})
    first = await create_task(client, name="立即回归", case_ids=[1])
    assert first.data["confirm_required"] is True
    assert first.data["preview"]["auto_start"] is True
    assert client.calls == []

    second = await create_task(
        client, name="立即回归", case_ids=[1], confirm_token=first.data["confirm_token"]
    )
    assert second.ok is True
    assert [path for _m, path, _b in client.calls] == ["/tasks"]

    # 不立即执行的创建保持免确认
    client.calls.clear()
    scheduled = await create_task(
        client, name="定时回归", case_ids=[1], schedule_type="SCHEDULED", scheduled_at="2030-01-01 00:00"
    )
    assert scheduled.ok is True
    assert [path for _m, path, _b in client.calls] == ["/tasks"]


async def test_cross_project_releases_require_confirmation() -> None:
    """T22（MCP-03）：发布到业务域、发布 Prompt 新版本、候选转正 / 转交等跨项目传播动作必须确认。"""
    from agent_eval.mcp.tools.infra import manage_environment, manage_prompt
    from agent_eval.mcp.tools.ops import manage_candidate

    writes: dict[str, tuple[str, str]] = {
        "env_publish": ("PUT", "/environments/5"),
        "prompt_version": ("POST", "/prompts/3/versions"),
        "prompt_publish": ("POST", "/prompts/3/publish-to-domain"),
        "candidate_promote": ("POST", "/candidates/8/promote"),
        # D6-01：候选转交对齐统一审批（真实路由 POST /approvals），不再指向不存在的路径
        "candidate_transfer": ("POST", "/approvals"),
    }
    client = FakeClient(
        {
            ("GET", "/environments/5/usage"): {"case_count": 1},
            ("GET", "/prompts/3/usage"): {"ref_count": 4},
            ("GET", "/prompts/3/impact"): {"projects": [1, 2]},
            ("GET", "/candidates/8"): {"id": 8},
            ("POST", "/prompts/3/versions"): {"version": 2},
            ("POST", "/prompts/3/publish-to-domain"): {"ok": True},
            ("POST", "/candidates/8/promote"): {"case_id": 90},
            ("POST", "/approvals"): {"count": 1},
        }
    )

    async def first_calls() -> list[Any]:
        return [
            await manage_environment(client, action="publish_to_domain", env_id=5),
            await manage_prompt(
                client, action="create_version", template_id=3, payload={"content": "v2"}
            ),
            await manage_prompt(client, action="publish_to_domain", template_id=3),
            await manage_candidate(client, action="promote", candidate_id=8),
            await manage_candidate(client, action="transfer_to_dev", candidate_id=8),
        ]

    previews = await first_calls()
    for preview in previews:
        assert preview.data["confirm_required"] is True, preview.summary
    for name, (method, path) in writes.items():
        assert (method, path) not in {(m, p) for m, p, _b in client.calls}, name

    confirmed = [
        await manage_environment(
            client,
            action="publish_to_domain",
            env_id=5,
            confirm_token=previews[0].data["confirm_token"],
        ),
        await manage_prompt(
            client,
            action="create_version",
            template_id=3,
            payload={"content": "v2"},
            confirm_token=previews[1].data["confirm_token"],
        ),
        await manage_prompt(
            client,
            action="publish_to_domain",
            template_id=3,
            confirm_token=previews[2].data["confirm_token"],
        ),
        await manage_candidate(
            client,
            action="promote",
            candidate_id=8,
            confirm_token=previews[3].data["confirm_token"],
        ),
        await manage_candidate(
            client,
            action="transfer_to_dev",
            candidate_id=8,
            confirm_token=previews[4].data["confirm_token"],
        ),
    ]
    assert all(item.ok is True for item in confirmed), [item.summary for item in confirmed]
    called = {(m, p) for m, p, _b in client.calls}
    for name, request in writes.items():
        assert request in called, name

    # 参数变化后原 confirm_token 失效：必须重新预览确认
    client.calls.clear()
    tampered = await manage_environment(
        client,
        action="publish_to_domain",
        env_id=5,
        confirm_token=previews[0].data["confirm_token"],
    )
    assert tampered.data["confirm_required"] is True
    assert ("PUT", "/environments/5") not in {(m, p) for m, p, _b in client.calls}


# --------------------------------------------------------------------------- #
# MCP-08 / MCP-11 / MCP-14：密钥明文门禁、工具可见性、大响应上限（T29-T32）
# --------------------------------------------------------------------------- #


async def test_disabling_secret_mask_requires_confirmation() -> None:
    """T29（MCP-08）：mask_secrets=False 首次调用只返回确认预览，不读取任何数据。"""
    from agent_eval.mcp.tools.executions import raw_excerpt
    from agent_eval.mcp.tools.infra import (
        environment_variables_and_debug as env_variables_tool,
    )
    from agent_eval.mcp.tools.infra import (
        manage_environment,
        manage_model,
    )

    client = FakeClient(
        {
            ("GET", "/environments/5"): {"id": 5, "password": "******"},
            ("GET", "/models/3"): {"id": 3, "api_key": "******"},
            ("GET", "/executions/9/raw"): {
                "turns": [{"turn": 1, "request": {"q": "x"}, "response": {"a": "y"}}]
            },
            ("GET", "/environments/5/variables"): [{"key": "K"}],
        }
    )
    first_calls = [
        await manage_environment(client, action="get", env_id=5, mask_secrets=False),
        await env_variables_tool(client, action="list_variables", env_id=5, mask_secrets=False),
        await manage_model(client, action="get", model_id=3, mask_secrets=False),
        await raw_excerpt(client, execution_id=9, mask_secrets=False),
    ]
    for pending in first_calls:
        assert pending.data["confirm_required"] is True, pending.summary
        assert "明文" in pending.summary
        assert pending.data["preview"]["mask_secrets"] is False
    # 未确认前不得读取任何数据
    assert client.calls == []

    confirmed = [
        await manage_environment(
            client,
            action="get",
            env_id=5,
            mask_secrets=False,
            confirm_token=first_calls[0].data["confirm_token"],
        ),
        await env_variables_tool(
            client,
            action="list_variables",
            env_id=5,
            mask_secrets=False,
            confirm_token=first_calls[1].data["confirm_token"],
        ),
        await manage_model(
            client,
            action="get",
            model_id=3,
            mask_secrets=False,
            confirm_token=first_calls[2].data["confirm_token"],
        ),
        await raw_excerpt(
            client,
            execution_id=9,
            mask_secrets=False,
            confirm_token=first_calls[3].data["confirm_token"],
        ),
    ]
    assert all(item.ok is True for item in confirmed), [item.summary for item in confirmed]
    assert len(client.calls) == 4
    # 默认（mask_secrets=True）不需要确认
    client.calls.clear()
    await manage_environment(client, action="get", env_id=5)
    assert len(client.calls) == 1


async def test_unmask_without_secret_scope_never_returns_plaintext() -> None:
    """T30（MCP-08）：令牌没有密钥明文读取权限时，即便关闭脱敏并完成确认，后端也不返回明文。"""
    import httpx
    from sqlalchemy import delete, select
    from test_rbac_and_onboarding import _login, _make_user

    from agent_eval.db.session import open_bypass_session
    from agent_eval.main import app
    from agent_eval.models.user import SysUser
    from agent_eval.models.workspace import SysApiToken

    suffix = uuid.uuid4().hex[:8]
    username = f"mcp_unmask_{suffix}"
    secret = f"SECRET-TOKEN-{suffix}"
    async with open_bypass_session() as db:
        user = await _make_user(db, username, project_memberships=(("ask-bill-dev", "PROJECT_RUNNER"),))
        user_id = int(user.id)
        dev_id = int(
            (await db.execute(select(Project.id).where(Project.code == "ask-bill-dev"))).scalar_one()
        )
        await db.commit()
    provider_id = token_id = None
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as api:
            _, headers = await _login(api, username)
            scoped = {**headers, "X-Project-Id": str(dev_id)}
            created = await api.post(
                "/telemetry-providers",
                headers=scoped,
                json={
                    "code": f"MCP-UNMASK-{suffix.upper()}",
                    "name": "MCP 脱敏门禁",
                    "provider_type": "GENERIC_HTTP",
                    "scope": "STAGE",
                    "base_url": "http://127.0.0.1:9",
                    "auth_config": {"token": secret, "headers": {"X-Env": "qa"}},
                },
            )
            assert created.status_code == 201, created.text
            provider_id = int(created.json()["id"])
            minted = await api.post(
                "/auth/tokens",
                headers=headers,
                json={
                    "name": "mcp-unmask-pat",
                    # 只有 environment:read / environment:write，没有 environment:secret_read / model:secret_read
                    "scopes": ["environment:read", "environment:write"],
                    "scope_type": "PROJECT",
                    "project_id": dev_id,
                    "expires_in_days": 30,
                },
            )
            assert minted.status_code == 201, minted.text
            token_id = int(minted.json()["id"])
            raw = minted.json()["token"]

            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(transport=transport, base_url="http://t") as mcp,
            ):
                mcp_headers = {
                    "Accept": "application/json, text/event-stream",
                    "Content-Type": "application/json",
                    "MCP-Protocol-Version": "2025-06-18",
                    "Authorization": f"Bearer {raw}",
                }

                async def call_unmask(confirm_token: str | None) -> dict[str, Any]:
                    arguments: dict[str, Any] = {
                        "action": "get",
                        "provider_id": provider_id,
                        "mask_secrets": False,
                    }
                    if confirm_token:
                        arguments["confirm_token"] = confirm_token
                    response = await mcp.post(
                        "/mcp",
                        headers=mcp_headers,
                        json={
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "tools/call",
                            "params": {"name": "manage_telemetry_provider", "arguments": arguments},
                        },
                    )
                    return response.json()["result"]["structuredContent"]

                preview = await call_unmask(None)
                assert preview["data"]["confirm_required"] is True
                unmasked = await call_unmask(preview["data"]["confirm_token"])
                assert unmasked["ok"] is True, unmasked
                assert secret not in json.dumps(unmasked, ensure_ascii=False)

            direct = await api.get(
                f"/telemetry-providers/{provider_id}",
                headers={"Authorization": f"Bearer {raw}", "X-Project-Id": str(dev_id)},
            )
            assert direct.status_code == 200, direct.text
            assert secret not in direct.text
    finally:
        async with open_bypass_session() as db:
            if token_id is not None:
                await db.execute(delete(SysApiToken).where(SysApiToken.id == token_id))
            if provider_id is not None:
                from agent_eval.models.telemetry_provider import TelemetryProvider

                await db.execute(delete(TelemetryProvider).where(TelemetryProvider.id == provider_id))
            await db.execute(delete(ProjectMember).where(ProjectMember.user_id == user_id))
            await db.execute(delete(sys_user_role).where(sys_user_role.c.user_id == user_id))
            await db.execute(delete(SysUser).where(SysUser.id == user_id))
            await db.commit()


def test_tool_visibility_matches_backend_action_permissions() -> None:
    """T31（MCP-11）：工具可见性所需 scope 与后端各动作的真实权限对齐。"""

    def visible(scopes: set[str]) -> set[str]:
        tools = [SimpleNamespace(name=name) for name in ALL_TOOL_NAMES]
        scopes_token = mcp_scopes_var.set(frozenset(scopes))
        type_token = mcp_token_scope_type_var.set("USER")
        try:
            return {str(tool.name) for tool in filter_tools_for_token(tools)}
        finally:
            mcp_token_scope_type_var.reset(type_token)
            mcp_scopes_var.reset(scopes_token)

    # 只读令牌看不到任何写工具
    assert not (visible({"case:read"}) & {"control_task", "manage_case_flow", "manage_candidate", "import_or_export_cases", "update_task_config"})
    # control_task：task:stop / task:create / execution:retry 任一即可见
    for scope in ("task:stop", "task:create", "execution:retry"):
        assert "control_task" in visible({scope}), scope
    # manage_case_flow 的全部动作在后端都要求 case_flow:pull
    assert "manage_case_flow" not in visible({"case:read"})
    assert "manage_case_flow" in visible({"case_flow:pull"})
    # manage_candidate：candidate:triage / candidate:promote 任一即可见
    assert "manage_candidate" in visible({"candidate:triage"})
    assert "manage_candidate" in visible({"candidate:promote"})
    assert "manage_candidate" not in visible({"candidate:read"})
    # import_or_export_cases：导入需要 case:import，导出需要 case:export
    assert "import_or_export_cases" in visible({"case:export"})
    assert "import_or_export_cases" in visible({"case:import"})


async def test_large_responses_are_bounded(monkeypatch) -> None:
    """T32（MCP-14）：导出、版本快照、事实取证与任务失败聚合都有字节 / 条数硬上限。"""
    from agent_eval.core.config import settings
    from agent_eval.mcp.tools.cases import (
        case_detail,
        case_revisions,
        import_or_export_cases,
    )
    from agent_eval.mcp.tools.tasks import task_failures
    from agent_eval.services.io.excel import export_cases_xlsx

    monkeypatch.setattr(settings, "mcp_raw_max_bytes", 512)
    heavy = "x" * 2000

    class _IoClient(FakeClient):
        def __init__(self) -> None:
            super().__init__()
            self.uploads = 0

        async def request_bytes(self, method, path, *, params=None, timeout=None):
            return export_cases_xlsx(
                [
                    {"code": f"EXP-{index}", "name": heavy, "case_type": "SINGLE"}
                    for index in range(20)
                ],
                [],
            )

        async def request_json(self, method, path, *, params=None, json_body=None, timeout=None):
            if path == "/cases/fields":
                return []
            return {"ok": True}

    exported = await import_or_export_cases(_IoClient(), action="export")
    assert exported.truncated is True
    assert exported.data["export"]["case_count"] == 20
    assert exported.data["export"]["truncated"] is True
    assert "excerpt" in exported.data["export"]["items"]

    revisions = await case_revisions(
        FakeClient({("GET", "/cases/1/revisions"): [{"version": index, "snapshot": heavy} for index in range(20)]}),
        case_id=1,
        include_snapshot=True,
    )
    assert revisions.truncated is True
    assert "excerpt" in revisions.data["items"]

    detail = await case_detail(
        FakeClient({("GET", "/cases/1"): {"id": 1, "code": "C-1"}, ("GET", "/cases/1/facts"): {"facts": [heavy] * 20}}),
        case_id=1,
        include_facts=True,
    )
    assert detail.truncated is True
    assert "excerpt" in detail.data["facts"]

    class _HugeTaskClient(FakeClient):
        async def request_json(self, method, path, *, params=None, json_body=None, timeout=None):
            if path.endswith("/executions"):
                return {
                    "items": [
                        {"id": index, "pass_flag": True, "status": "COMPLETED"}
                        for index in range(200)
                    ],
                    "total": 100000,
                }
            return {"ok": True}

    failures = await task_failures(_HugeTaskClient(), task_id=1, include_retry_candidates=False)
    assert failures.data["scan_truncated"] is True
    assert failures.truncated is True
    assert failures.data["counts"]["scanned_cases"] == 4000

