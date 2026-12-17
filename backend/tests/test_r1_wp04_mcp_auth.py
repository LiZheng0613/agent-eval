"""R1-WP04 回归：MCP 权限并集（R1-A38）、drain_old keep_version（R1-A34）、
ignore_upstream 两阶段确认（R1-D09）与 PAT ws-ticket 403（R1-A39）。
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select
from test_arch007_mcp import ALL_TOOL_NAMES, FakeClient

from agent_eval.api.v1 import auth as auth_api
from agent_eval.core.context import (
    mcp_actor_id_var,
    mcp_scopes_var,
    mcp_token_scope_type_var,
)
from agent_eval.core.control_store import control_store
from agent_eval.core.exceptions import AppError
from agent_eval.mcp.client import BackendError
from agent_eval.mcp.tools import _WRITE_TOOL_REQUIREMENTS, filter_tools_for_token
from agent_eval.mcp.tools.admin import manage_ops_workers_impl
from agent_eval.mcp.tools.case_flow import manage_case_flow_impl


def _visible(scopes: set[str], *, scope_type: str = "USER") -> set[str]:
    tools = [SimpleNamespace(name=name) for name in ALL_TOOL_NAMES]
    scope_token = mcp_token_scope_type_var.set(scope_type)
    scopes_token = mcp_scopes_var.set(frozenset(scopes))
    try:
        return {str(tool.name) for tool in filter_tools_for_token(tools)}
    finally:
        mcp_scopes_var.reset(scopes_token)
        mcp_token_scope_type_var.reset(scope_token)


def test_a38_write_tool_requirements_cover_all_action_permissions() -> None:
    assert _WRITE_TOOL_REQUIREMENTS["manage_case"] == (
        "case:create",
        "case:update",
        "case:delete",
    )
    assert set(_WRITE_TOOL_REQUIREMENTS["manage_case_governance"]) == {
        "case:update",
        "case:review",
        "case:freeze",
        "case:rollback",
    }
    assert set(_WRITE_TOOL_REQUIREMENTS["manage_case_flow"]) == {
        "case_flow:pull",
        "case:update",
    }
    assert set(_WRITE_TOOL_REQUIREMENTS["manage_model"]) == {
        "model:write",
        "model:test",
    }
    assert set(_WRITE_TOOL_REQUIREMENTS["manage_access_and_audit"]) >= {
        "audit:read",
        "user:write",
        "user:reset_password",
        "role:write",
        "role:assign",
    }
    assert set(_WRITE_TOOL_REQUIREMENTS["manage_capability_and_datasource"]) == {
        "capability:write",
        "capability:execute",
    }
    assert set(_WRITE_TOOL_REQUIREMENTS["manage_maintenance"]) == {
        "maintenance:read",
        "maintenance:write",
    }
    assert set(_WRITE_TOOL_REQUIREMENTS["manage_ops_workers"]) == {
        "ops:workers:drain",
        "ops:workers:read",
        "ops:platform:read",
    }

    # 任一动作 scope 即可见；只读无关 scope 保持隐藏（fail-closed）。
    for scope in ("case:create", "case:update", "case:delete"):
        assert "manage_case" in _visible({scope}), scope
    for scope in ("case:update", "case:review", "case:freeze", "case:rollback"):
        assert "manage_case_governance" in _visible({scope}), scope
    for scope in ("case_flow:pull", "case:update"):
        assert "manage_case_flow" in _visible({scope}), scope
    for scope in ("model:write", "model:test"):
        assert "manage_model" in _visible({scope}), scope
    for scope in (
        "audit:read",
        "user:write",
        "user:reset_password",
        "role:write",
        "role:assign",
    ):
        assert "manage_access_and_audit" in _visible({scope}, scope_type="GLOBAL"), scope
    for scope in ("capability:write", "capability:execute"):
        assert "manage_capability_and_datasource" in _visible({scope}), scope
    for scope in ("maintenance:read", "maintenance:write"):
        assert "manage_maintenance" in _visible({scope}, scope_type="GLOBAL"), scope
    for scope in ("ops:workers:drain", "ops:workers:read", "ops:platform:read"):
        assert "manage_ops_workers" in _visible({scope}, scope_type="GLOBAL"), scope

    read_only = _visible({"case:read", "dashboard:read"})
    assert not (
        read_only
        & {
            "manage_case",
            "manage_case_governance",
            "manage_case_flow",
            "manage_model",
        }
    )
    global_read_only = _visible({"case:read", "dashboard:read"}, scope_type="GLOBAL")
    assert not (
        global_read_only
        & {
            "manage_access_and_audit",
            "manage_maintenance",
            "manage_ops_workers",
        }
    )


@pytest.mark.asyncio
async def test_a34_manage_ops_workers_drain_old_requires_keep_version() -> None:
    client = FakeClient(
        {
            ("GET", "/ops/workers"): {"workers": [{"worker_id": "w1", "version": "v1"}]},
            ("POST", "/ops/workers/drain-old"): {
                "keep_version": "v2",
                "drained": ["w1"],
            },
        }
    )
    actor_token = mcp_actor_id_var.set(4242)
    try:
        # 缺参数必须在 stage1 之前校验失败，且不向后端发起预览请求。
        for bad_value in (None, "", "   "):
            with pytest.raises(BackendError) as exc:
                await manage_ops_workers_impl(
                    client, action="drain_old", keep_version=bad_value
                )
            assert exc.value.status_code == 422
            assert "keep_version" in exc.value.message
        assert client.calls == []

        preview = await manage_ops_workers_impl(
            client, action="drain_old", keep_version="v2"
        )
        assert preview.data["confirm_required"] is True
        assert [call[0] for call in client.calls] == ["GET"]
        assert not any(call[1] == "/ops/workers/drain-old" for call in client.calls)

        # keep_version 纳入确认指纹：改用其它版本必须重新预览，不得执行 POST。
        mismatch = await manage_ops_workers_impl(
            client,
            action="drain_old",
            keep_version="v3",
            confirm_token=preview.data["confirm_token"],
        )
        assert mismatch.data["confirm_required"] is True
        assert not any(call[1] == "/ops/workers/drain-old" for call in client.calls)

        preview2 = await manage_ops_workers_impl(
            client, action="drain_old", keep_version="v2"
        )
        executed = await manage_ops_workers_impl(
            client,
            action="drain_old",
            keep_version="v2",
            confirm_token=preview2.data["confirm_token"],
        )
        assert executed.ok is True
        posts = [
            call
            for call in client.calls
            if call[0] == "POST" and call[1] == "/ops/workers/drain-old"
        ]
        assert len(posts) == 1
        assert posts[0][2]["json"] == {"keep_version": "v2"}
    finally:
        mcp_actor_id_var.reset(actor_token)


@pytest.mark.asyncio
async def test_d09_manage_case_flow_ignore_upstream_requires_two_phase_confirm() -> None:
    client = FakeClient(
        {
            ("GET", "/cases/77"): {"id": 77, "code": "DEV-CASE-77"},
            ("GET", "/case-flow/cases/77/upstream-diff"): {
                "dev_case_id": 77,
                "total": 1,
                "changes": [{"path": "query"}],
            },
            ("POST", "/case-flow/cases/77/ignore-upstream"): {
                "dev_case_id": 77,
                "ignored_upstream_version": 3,
            },
        }
    )
    actor_token = mcp_actor_id_var.set(4243)
    try:
        first = await manage_case_flow_impl(
            client, action="ignore_upstream", case_id=77
        )
        assert first.data["confirm_required"] is True
        preview = first.data["preview"]
        assert preview["action"] == "ignore_upstream"
        assert preview["case_id"] == 77
        assert preview["case"]["id"] == 77
        assert preview["upstream_diff"]["total"] == 1
        assert not any(
            call[0] == "POST" and call[1].endswith("/ignore-upstream")
            for call in client.calls
        )

        executed = await manage_case_flow_impl(
            client,
            action="ignore_upstream",
            case_id=77,
            confirm_token=first.data["confirm_token"],
        )
        assert executed.ok is True
        assert any(
            call[0] == "POST"
            and call[1] == "/case-flow/cases/77/ignore-upstream"
            for call in client.calls
        )
    finally:
        mcp_actor_id_var.reset(actor_token)


@pytest.mark.asyncio
async def test_a39_ws_ticket_rejects_pat_and_keeps_jwt_ticket_behavior(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    issued: list[str] = []

    async def fake_issue(token: str, ttl_seconds: int = 60) -> str:
        issued.append(token)
        return "ticket-jwt-only"

    monkeypatch.setattr(control_store, "issue_ws_ticket", fake_issue)

    with pytest.raises(AppError) as pat_error:
        await auth_api.ws_ticket(
            SimpleNamespace(headers={"authorization": "Bearer ae_pat_secret"}),
            user=SimpleNamespace(id=7, is_pat=True),  # type: ignore[arg-type]
        )
    assert pat_error.value.status_code == 403
    assert pat_error.value.code == "PAT_WS_TICKET_UNSUPPORTED"
    assert "Authorization" in pat_error.value.message
    assert issued == []

    response = await auth_api.ws_ticket(
        SimpleNamespace(headers={"authorization": "Bearer jwt.header.payload"}),
        user=SimpleNamespace(id=7, is_pat=False),  # type: ignore[arg-type]
    )
    assert response == {"ticket": "ticket-jwt-only", "expires_in": 60, "user_id": 7}
    assert issued == ["jwt.header.payload"]

    with pytest.raises(AppError) as missing_error:
        await auth_api.ws_ticket(
            SimpleNamespace(headers={}),
            user=SimpleNamespace(id=7, is_pat=False),  # type: ignore[arg-type]
        )
    assert missing_error.value.status_code == 401


@pytest.mark.asyncio
async def test_a39_ws_ticket_pat_api_and_jwt_ticket_single_use() -> None:
    from agent_eval.db.session import open_bypass_session
    from agent_eval.main import app
    from agent_eval.models.workspace import Project

    async with open_bypass_session() as db:
        project_id = await db.scalar(
            select(Project.id).where(Project.code == "ask-bill-dev")
        )
    assert project_id is not None
    token_id: int | None = None
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test/api/v1"
        ) as http:
            login = await http.post(
                "/auth/login", json={"username": "admin", "password": "admin123"}
            )
            assert login.status_code == 200, login.text
            access = login.json()["access_token"]
            admin_headers = {"Authorization": f"Bearer {access}"}
            created = await http.post(
                "/auth/tokens",
                headers=admin_headers,
                json={
                    "name": f"r1a39-pat-{uuid.uuid4().hex[:8]}",
                    "scopes": ["case:read"],
                    "scope_type": "PROJECT",
                    "project_id": int(project_id),
                    "expires_in_days": 1,
                },
            )
            assert created.status_code == 201, created.text
            token_id = int(created.json()["id"])
            raw_pat = created.json()["token"]
            rejected = await http.post(
                "/auth/ws-ticket",
                headers={"Authorization": f"Bearer {raw_pat}"},
            )
            assert rejected.status_code == 403, rejected.text
            assert "Authorization" in rejected.text

            ticket_response = await http.post(
                "/auth/ws-ticket",
                headers=admin_headers,
            )
            assert ticket_response.status_code == 200, ticket_response.text
            ticket = ticket_response.json()["ticket"]
            assert await control_store.consume_ws_ticket(ticket) == access
            assert await control_store.consume_ws_ticket(ticket) is None
            if token_id is not None:
                revoked = await http.delete(
                    f"/auth/tokens/{token_id}", headers=admin_headers
                )
                assert revoked.status_code == 200, revoked.text
