"""WP-05 P3 sweep regressions (AUDIT-042 / 043 / 045 / 047 / 048 / 052 / 053 / 054 / 055 / 056 / 057 / 060 / 061)."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from test_arch007_mcp import FakeClient

from agent_eval.api.v1 import ws as ws_module
from agent_eval.api.v1.environments import _assert_visibility_transition
from agent_eval.core.cache import (
    _SINGLEFLIGHT_BACKOFF_SECONDS,
    _SINGLEFLIGHT_WAIT_ROUNDS,
)
from agent_eval.core.context import (
    CurrentUser,
    current_permissions_var,
    current_project_stage_var,
    mcp_scopes_var,
    mcp_token_scope_type_var,
)
from agent_eval.core.exceptions import ForbiddenError, ValidationError
from agent_eval.core.security import validate_password_strength
from agent_eval.mcp.tools import filter_resources_for_token, filter_tools_for_token
from agent_eval.mcp.tools.dashboard import manage_notifications_impl
from agent_eval.models.test_case import TestCase as CaseModel
from agent_eval.services.engine.scheduler import emit_task_terminal_notification
from agent_eval.services.io.excel import (
    MAX_CASE_EXPORT_ROWS,
    _parse_cell,
    _safe_excel_value,
    export_cases_xlsx,
    parse_excel,
)
from agent_eval.services.notifications.matcher import in_quiet_hours, quiet_hours_end
from agent_eval.services.storage.trace_store import trace_store
from agent_eval.services.templating.engine import (
    MAX_RENDER_OUTPUT_CHARS,
    render_text,
)


# --------------------------------------------------------------------------- #
# AUDIT-043：生产环境拒绝 query token
# --------------------------------------------------------------------------- #
async def test_ws_query_token_is_rejected_in_production(monkeypatch) -> None:
    monkeypatch.setattr(ws_module, "settings", SimpleNamespace(is_production=True))
    assert await ws_module._resolve_ws_token("jwt-plain", None) is None

    monkeypatch.setattr(ws_module, "settings", SimpleNamespace(is_production=False))
    assert await ws_module._resolve_ws_token("jwt-plain", None) == "jwt-plain"


# --------------------------------------------------------------------------- #
# AUDIT-045：Excel 公式前缀往返还原
# --------------------------------------------------------------------------- #
def test_excel_formula_quote_prefix_roundtrip() -> None:
    rows = [
        {
            "code": "CASE-P3-1",
            "case_type": "SINGLE",
            "name": "普通'引号",
            "query": "+8613800138000",
            "description": "-5 元",
            "expected_answer": "=SUM(A1)",
        }
    ]
    content = export_cases_xlsx(rows)
    parsed = parse_excel(content)
    assert len(parsed) == 1
    item = parsed[0]
    assert item["query"] == "+8613800138000"
    assert item["description"] == "-5 元"
    assert item["expected_answer"] == "=SUM(A1)"
    assert item["name"] == "普通'引号"
    # 导出仍保留防公式注入前缀
    assert _safe_excel_value("=SUM(A1)") == "'=SUM(A1)"
    assert _parse_cell("description", "'普通'引号") == "'普通'引号"


# --------------------------------------------------------------------------- #
# AUDIT-047 / 048：模型索引与导出上限
# --------------------------------------------------------------------------- #
def test_test_case_code_index_matches_migration() -> None:
    indexes = {index.name: index for index in CaseModel.__table__.indexes}
    assert "ix_test_case_code" not in indexes
    project_code = indexes["uq_test_case_project_code"]
    assert project_code.unique is True
    assert [column.name for column in project_code.columns] == ["project_id", "code"]


def test_case_export_rejects_oversized_batch() -> None:
    rows = [{"code": f"C{i}", "case_type": "SINGLE"} for i in range(MAX_CASE_EXPORT_ROWS + 1)]
    with pytest.raises(ValidationError):
        export_cases_xlsx(rows)


# --------------------------------------------------------------------------- #
# AUDIT-053：通用 {% for %} 循环预算与流式输出上限
# --------------------------------------------------------------------------- #
def test_generic_for_loop_budget_covers_non_range_iterables() -> None:
    errors: list[str] = []
    render_text("{% for x in xs %}{{ x }}{% endfor %}", {"xs": list(range(20_000))}, errors)
    assert errors and "循环总步数" in errors[0]


def test_nested_list_loop_budget_fails_before_large_allocation() -> None:
    errors: list[str] = []
    render_text(
        "{% for row in rows %}{% for cell in row %}{{ cell }}{% endfor %}{% endfor %}",
        {"rows": [list(range(200)) for _ in range(200)]},
        errors,
    )
    assert errors and "循环总步数" in errors[0]


def test_streaming_concat_stops_at_output_limit() -> None:
    errors: list[str] = []
    render_text(
        "{% for i in range(1000) %}" + '{{ "y" * 20000 }}' + "{% endfor %}",
        {},
        errors,
    )
    assert errors and f"{MAX_RENDER_OUTPUT_CHARS} 字符" in errors[0]


def test_for_over_non_iterable_raises_type_error() -> None:
    """非可迭代对象必须同步报 TypeError，不能被生成器吞成零次循环。"""
    errors: list[str] = []
    render_text("{% for x in num %}{{ x }}{% endfor %}", {"num": 123}, errors)
    assert errors and "'int' object is not iterable" in errors[0]


def test_for_loop_length_keeps_sized_iterables() -> None:
    """包装迭代器后 loop.length / loop.index 仍按原始 Sized 长度计算。"""
    errors: list[str] = []
    rendered, _ = render_text(
        "{% for x in items %}{{ loop.index }}/{{ loop.length }},{% endfor %}",
        {"items": ["a", "b", "c"]},
        errors,
    )
    assert errors == []
    assert rendered == "1/3,2/3,3/3,"


# --------------------------------------------------------------------------- #
# AUDIT-056：免打扰时区
# --------------------------------------------------------------------------- #
def test_quiet_hours_supports_iana_timezone() -> None:
    config = {"start": "08:00", "end": "09:00", "timezone": "Asia/Shanghai"}
    # UTC 00:30 = Asia/Shanghai 08:30
    assert in_quiet_hours(config, now=datetime(2026, 1, 1, 0, 30, tzinfo=UTC)) is True
    assert in_quiet_hours(config, now=datetime(2026, 1, 1, 2, 30, tzinfo=UTC)) is False


def test_quiet_hours_invalid_timezone_falls_back_safely() -> None:
    config = {"start": "00:00", "end": "23:59", "timezone": "Not/AZone"}
    assert in_quiet_hours(config, now=datetime(2026, 1, 1, 12, 0)) is True


def test_quiet_hours_end_respects_timezone() -> None:
    config = {"start": "22:00", "end": "08:00", "timezone": "UTC"}
    end = quiet_hours_end(config, now=datetime(2026, 1, 1, 23, 0, tzinfo=UTC))
    assert end == datetime(2026, 1, 2, 8, 0, tzinfo=UTC)


# --------------------------------------------------------------------------- #
# AUDIT-061：Singleflight 等待与锁 TTL 对齐；历史团队目录发现
# --------------------------------------------------------------------------- #
def test_singleflight_backoff_covers_lock_ttl() -> None:
    assert len(_SINGLEFLIGHT_BACKOFF_SECONDS) == _SINGLEFLIGHT_WAIT_ROUNDS
    assert sum(_SINGLEFLIGHT_BACKOFF_SECONDS) >= 2.5
    assert sum(_SINGLEFLIGHT_BACKOFF_SECONDS) <= 4.0


def test_trace_retention_discovers_previous_domain_dirs(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(
        "agent_eval.services.storage.trace_store.settings.trace_storage_dir",
        str(tmp_path),
    )
    legacy = tmp_path / "p_7"
    old_team = tmp_path / "old-domain" / "dev" / "p_7"
    current_team = tmp_path / "new-domain" / "qa" / "p_7"
    for path in (legacy, old_team, current_team):
        path.mkdir(parents=True)
    roots = trace_store._project_roots(
        7, domain_code="new-domain", stage="QA"
    )
    assert legacy in roots
    assert old_team in roots
    assert current_team in roots


# --------------------------------------------------------------------------- #
# AUDIT-055：工具 / 资源权限裁剪一致
# --------------------------------------------------------------------------- #
def test_tools_and_resources_filter_align_on_notification_scope() -> None:
    tools = [
        SimpleNamespace(name="list_notifications"),
        SimpleNamespace(name="manage_notifications"),
        SimpleNamespace(name="search_cases"),
    ]
    resources = [
        SimpleNamespace(name="my_projects"),
        SimpleNamespace(name="my_inbox"),
        SimpleNamespace(name="case_detail"),
    ]
    scope_token = mcp_token_scope_type_var.set("USER")
    scopes_token = mcp_scopes_var.set(frozenset({"notification:read"}))
    try:
        names = {item.name for item in filter_tools_for_token(tools)}
        assert "list_notifications" in names and "manage_notifications" in names
        resource_names = {item.name for item in filter_resources_for_token(resources)}
        assert resource_names == {"my_projects", "my_inbox"}
    finally:
        mcp_scopes_var.reset(scopes_token)
        mcp_token_scope_type_var.reset(scope_token)

    scope_token = mcp_token_scope_type_var.set("USER")
    scopes_token = mcp_scopes_var.set(frozenset({"case:read"}))
    try:
        names = {item.name for item in filter_tools_for_token(tools)}
        assert "list_notifications" not in names and "manage_notifications" not in names
        resource_names = {item.name for item in filter_resources_for_token(resources)}
        assert resource_names == {"my_projects", "case_detail"}
    finally:
        mcp_scopes_var.reset(scopes_token)
        mcp_token_scope_type_var.reset(scope_token)


async def test_resource_templates_filter_align_with_resources_list() -> None:
    """resources/templates/list 必须与 resources/list 同口径裁剪。"""
    from mcp import types
    from mcp.server.fastmcp import FastMCP

    from agent_eval.mcp.server import _install_dynamic_tool_filter

    mcp = FastMCP("p3-resource-template-filter")

    @mcp.resource("agent-eval://cases/{case_id}", name="case_detail")
    async def case_detail(case_id: str) -> str:
        return ""

    @mcp.resource("agent-eval://tasks/{task_id}", name="task_progress")
    async def task_progress(task_id: str) -> str:
        return ""

    _install_dynamic_tool_filter(mcp)
    handler = mcp._mcp_server.request_handlers[types.ListResourceTemplatesRequest]

    scope_token = mcp_token_scope_type_var.set("USER")
    scopes_token = mcp_scopes_var.set(frozenset({"task:read"}))
    try:
        result = await handler(
            types.ListResourceTemplatesRequest(method="resources/templates/list")
        )
        names = {item.name for item in result.root.resourceTemplates}
        assert names == {"task_progress"}
    finally:
        mcp_scopes_var.reset(scopes_token)
        mcp_token_scope_type_var.reset(scope_token)

    scope_token = mcp_token_scope_type_var.set("USER")
    scopes_token = mcp_scopes_var.set(frozenset({"case:read"}))
    try:
        result = await handler(
            types.ListResourceTemplatesRequest(method="resources/templates/list")
        )
        names = {item.name for item in result.root.resourceTemplates}
        assert names == {"case_detail"}
    finally:
        mcp_scopes_var.reset(scopes_token)
        mcp_token_scope_type_var.reset(scope_token)


# --------------------------------------------------------------------------- #
# AUDIT-057：MCP 通道 CRUD 与 pass_rate_drop 发射
# --------------------------------------------------------------------------- #
async def test_mcp_notification_channel_crud() -> None:
    client = FakeClient(
        {
            ("GET", "/notifications/channels"): [{"id": 5, "name": "hook"}],
            ("POST", "/notifications/channels"): {"id": 5, "name": "hook"},
            ("PATCH", "/notifications/channels/5"): {"id": 5, "name": "hook2"},
        }
    )
    created = await manage_notifications_impl(
        client,
        action="create_channel",
        payload={"name": "hook", "channel_type": "GENERIC_WEBHOOK"},
    )
    assert created.data["id"] == 5
    updated = await manage_notifications_impl(
        client,
        action="update_channel",
        channel_id=5,
        payload={"name": "hook2"},
    )
    assert updated.data["name"] == "hook2"

    pending = await manage_notifications_impl(
        client, action="delete_channel", channel_id=5
    )
    token = pending.data["confirm_token"]
    assert pending.data["confirm_required"] is True
    assert ("DELETE", "/notifications/channels/5") not in [
        (method, path) for method, path, _ in client.calls
    ]
    done = await manage_notifications_impl(
        client, action="delete_channel", channel_id=5, confirm_token=token
    )
    assert done.data == {"deleted": True}
    assert ("DELETE", "/notifications/channels/5") in [
        (method, path) for method, path, _ in client.calls
    ]


async def test_pass_rate_drop_has_no_hardcoded_threshold(monkeypatch) -> None:
    emitted: list[str] = []

    async def fake_emit(event_type: str, **kwargs) -> None:
        emitted.append(event_type)

    monkeypatch.setattr(
        "agent_eval.services.notifications.emitter.emit_notification_event",
        fake_emit,
    )
    task = SimpleNamespace(
        id=91,
        code="T-91",
        name="任务",
        status="COMPLETED",
        total_cases=100,
        pass_count=96,
        fail_count=4,
        error_count=0,
        project_id=1,
        created_by="tester",
    )
    await emit_task_terminal_notification(
        task, metrics=SimpleNamespace(pass_rate=96.0)
    )
    # 96% > 旧硬编码 95%，仍必须发出事件，由订阅条件 pass_rate_below=98 决定投递。
    assert "quality.pass_rate_drop" in emitted


# --------------------------------------------------------------------------- #
# AUDIT-060：DEV 阶段仅 owner / 管理员可公开 PERSONAL 环境
# --------------------------------------------------------------------------- #
def test_dev_personal_to_shared_requires_owner_or_admin() -> None:
    user = CurrentUser(
        id=2,
        username="dev",
        display_name="Dev",
        roles=frozenset(),
        permissions=frozenset({"environment:write"}),
        is_admin=False,
    )
    env = SimpleNamespace(visibility="PERSONAL", owner_user_id=99)
    stage_token = current_project_stage_var.set("DEV")
    perms_token = current_permissions_var.set(frozenset({"environment:write"}))
    try:
        with pytest.raises(ForbiddenError):
            _assert_visibility_transition(env, {"visibility": "SHARED"}, user)
        # 环境归属人本人可转共享
        _assert_visibility_transition(
            SimpleNamespace(visibility="PERSONAL", owner_user_id=2),
            {"visibility": "SHARED"},
            user,
        )
    finally:
        current_permissions_var.reset(perms_token)
        current_project_stage_var.reset(stage_token)


# --------------------------------------------------------------------------- #
# AUDIT-062：密码首尾空白对称拒绝
# --------------------------------------------------------------------------- #
def test_password_surrounding_whitespace_is_rejected() -> None:
    with pytest.raises(ValueError, match="密码首尾不能包含空白字符"):
        validate_password_strength(" Str0ng-Passw0rd! ")
    assert validate_password_strength("Str0ng-Passw0rd!") == "Str0ng-Passw0rd!"