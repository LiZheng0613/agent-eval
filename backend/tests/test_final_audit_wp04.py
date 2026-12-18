"""Domain 4 终审回归：评分归一化/日期、MCP 确认矩阵、工具裁剪、compact 契约、rollback 与文档。"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from test_arch007_mcp import ALL_TOOL_NAMES, FakeClient

from agent_eval.core.context import (
    mcp_actor_id_var,
    mcp_scopes_var,
    mcp_token_id_var,
    mcp_token_scope_type_var,
)
from agent_eval.mcp.client import BackendError
from agent_eval.mcp.tools import (
    _READ_TOOL_REQUIREMENTS,
    _WRITE_TOOL_REQUIREMENTS,
    filter_tools_for_token,
)
from agent_eval.mcp.tools import executions as executions_tool
from agent_eval.mcp.tools import infra as infra_tool
from agent_eval.mcp.tools import tasks as tasks_tool
from agent_eval.mcp.tools.case_flow import manage_case_flow_impl
from agent_eval.schemas.case import AnswerEnvelope, CaseExecutionItem, FactAtom
from agent_eval.services.grading import normalize as grading_normalize
from agent_eval.services.grading.extras import _ungrounded_dates, classify_extras
from agent_eval.services.grading.matchers import (
    _canonical_dates,
    _full_dates,
    match_banned,
)
from agent_eval.services.grading.normalize import (
    contains_any,
    contains_any_unnegated,
    normalize_for_token_match,
    normalize_text,
)

ROOT = Path(__file__).resolve().parents[2]
DOCS_GUIDE = ROOT / "docs" / "guides" / "08-mcp-setup-and-subscription.md"
DOCS_ARCH = ROOT / "docs" / "architecture" / "06-notifications-and-mcp-integration.md"


@contextmanager
def _mcp_actor(actor_id: int = 990401):
    """隔离确认票据指纹使用的 actor / token / project 上下文。"""
    tokens = [
        (mcp_actor_id_var, mcp_actor_id_var.set(actor_id)),
        (mcp_token_id_var, mcp_token_id_var.set(actor_id % 1000)),
    ]
    try:
        yield
    finally:
        for var, token in reversed(tokens):
            var.reset(token)


def _visible(scopes: set[str], *, scope_type: str = "USER") -> set[str]:
    tools = [SimpleNamespace(name=name) for name in ALL_TOOL_NAMES]
    scope_token = mcp_token_scope_type_var.set(scope_type)
    scopes_token = mcp_scopes_var.set(frozenset(scopes))
    try:
        return {str(tool.name) for tool in filter_tools_for_token(tools)}
    finally:
        mcp_scopes_var.reset(scopes_token)
        mcp_token_scope_type_var.reset(scope_token)


# --------------------------------------------------------------------------- #
# R1-B-01：日期区间分隔符口径文档化 + 边界 / 区间矩阵
# --------------------------------------------------------------------------- #
def test_r1_b01_date_range_product_contract_is_documented_and_preserved() -> None:
    assert set(grading_normalize._DATE_RANGE_EXCLUDED) == {"~", "～", "…"}
    normalize_source = Path(grading_normalize.__file__).read_text(encoding="utf-8")
    assert "R1-B-01" in normalize_source
    assert "选项 1" in normalize_source
    assert "R1-B-01" in (grading_normalize.normalize_date_text.__doc__ or "")
    assert "~" in (grading_normalize.normalize_date_text.__doc__ or "")
    assert "选项 1" in (grading_normalize.normalize_date_text.__doc__ or "")

    # 仅 ~ / ～ / … 为确定性区间分隔符：不生成假完整日期
    for sep in ("~", "～", "…"):
        assert _full_dates(f"账期2025-03{sep}2025-04") == set()
        assert _canonical_dates(f"账期2025-03{sep}2025-04") == {"2025-03", "2025-04"}
        assert _full_dates(f"账期2025-03{sep}05") == set()
        assert _canonical_dates(f"账期2025-03{sep}05") == {"2025-03"}
        banned_05 = FactAtom(id="b05", kind="date", value="2025-03-05")
        assert match_banned(banned_05, f"账期2025-03{sep}05") is None

    # em dash / 波浪线变体仍作为日期分隔符：2025—03—05 等保持合法
    for sep in ("—", "〜", "∼", "˜"):
        text = f"2025{sep}03{sep}05"
        assert grading_normalize.normalize_date_text(text) == "2025-03-05", repr(sep)
        assert _full_dates(text) == {"2025-03-05"}, repr(sep)
        banned = FactAtom(id="b", kind="date", value="2025-03-05")
        assert match_banned(banned, f"账期 {text} 到期") == "2025-03-05"

    # 按当前契约 2025-03—05 仍视为完整日期 2025-03-05
    assert grading_normalize.normalize_date_text("2025-03—05") == "2025-03-05"
    assert _full_dates("2025-03—05") == {"2025-03-05"}
    assert _full_dates("账期2025-03—2025-04") == set()

    # (?!\d) / (?<!\d) 边界：超长数字串不得切片命中日期
    assert _full_dates("账期2025-03-051 结束") == set()
    assert _full_dates("编号12025-03-05") == set()
    assert _canonical_dates("编号12025-03-05") == set()
    assert _canonical_dates("账期2025-03") == {"2025-03"}
    assert _full_dates("账期2025-03") == set()


# --------------------------------------------------------------------------- #
# A4-04：normalize_text 先 NFKC 折叠再判可忽略字符
# --------------------------------------------------------------------------- #
def test_a4_04_normalize_text_folds_nfkc_before_ignorable_check() -> None:
    assert normalize_text("3．5") == "3.5"
    assert normalize_text("A－B") == "a-b"
    assert normalize_text("X＿Y") == "x_y"
    assert normalize_text("3．5") == normalize_text("3.5")
    assert normalize_text("A－B") == normalize_text("A-B")
    assert normalize_text("A～B") == normalize_text("A~B") == "ab"
    assert normalize_text("２０２６") == "2026"
    assert normalize_text("3，5") == normalize_text("3,5") == "35"
    assert normalize_for_token_match("3．5") == "3.5"

    assert contains_any("价格 3．5 元", ["3.5"]) == "3.5"
    assert contains_any("编号 A－B", ["a-b"]) == "a-b"
    # 既有禁用词/否定基座口径保持：全角横线在非数值词中仍作为可忽略分隔符
    assert contains_any_unnegated("含－税", ["含税"]) == "含税"
    assert contains_any_unnegated("不含 A－B", ["a-b"]) is None


# --------------------------------------------------------------------------- #
# A4-03：extras._ungrounded_dates 归一化期望日期并支持年月/完整日期粒度
# --------------------------------------------------------------------------- #
def test_a4_03_ungrounded_dates_normalizes_expected_formats_and_granularity() -> None:
    atom = [{"kind": "date", "value": "2026-10-31", "text": "2026年10月31日"}]
    for expected_value in (
        "2026-10-31",
        "2026/10/31",
        "2026年10月31日",
        "2026．10．31",
        "２０２６年１０月３１日",
        "2026—10—31",
        "2026年10月",  # 年月粒度匹配完整日期
        "2026-10",
    ):
        fact = FactAtom(id="due", kind="date", value=expected_value)
        assert _ungrounded_dates(atom, [fact]) == [], expected_value

    # 完整日期必须是同一天；仅共享年月不得误判有据
    other_day = [{"kind": "date", "value": "2026-10-15", "text": "2026-10-15"}]
    assert _ungrounded_dates(
        other_day, [FactAtom(id="due", kind="date", value="2026-10-31")]
    ) == ["2026-10-15"]
    assert _ungrounded_dates(
        [{"kind": "date", "value": "2026-11-01", "text": "2026-11-01"}],
        [FactAtom(id="due", kind="date", value="2026-10")],
    ) == ["2026-11-01"]

    # 无日期锚点时 strict 仍拦截、lenient 保持放行
    assert _ungrounded_dates(atom, [], strict=True) == ["2026年10月31日"]
    assert _ungrounded_dates(atom, [], strict=False) == []


def test_a4_03_classify_extras_strict_accepts_grounded_chinese_and_month_dates() -> None:
    envelope = AnswerEnvelope(
        must=[
            FactAtom(id="amount", kind="scalar", label="账单金额", value=100, unit="CNY"),
            FactAtom(id="due", kind="date", label="到期日", value="2026年10月"),
        ],
        extras_policy="strict",
    )
    answer = "本期账单金额 100 元，到期日 2026年10月31日。"
    items = classify_extras(answer, envelope, list(envelope.must), [])
    assert not any(item.kind == "unsupported" for item in items)
    assert any(item.kind == "grounded" for item in items)

    envelope_day = AnswerEnvelope(
        must=[
            FactAtom(id="amount", kind="scalar", label="账单金额", value=100, unit="CNY"),
            FactAtom(id="due", kind="date", label="到期日", value="2026/10/31"),
        ],
        extras_policy="strict",
    )
    grounded = classify_extras(answer, envelope_day, list(envelope_day.must), [])
    assert not any(item.kind == "unsupported" for item in grounded)


# --------------------------------------------------------------------------- #
# A4-02：get_task_failures(compact=True) 保留真实字段
# --------------------------------------------------------------------------- #
class _FakeMcp:
    def __init__(self) -> None:
        self.tools: dict[str, Any] = {}

    def tool(self, **kwargs: Any):
        def _decorator(fn: Any) -> Any:
            self.tools[str(kwargs.get("name"))] = fn
            return fn

        return _decorator


@pytest.mark.asyncio
async def test_a4_02_compact_task_failures_keeps_real_schema_fields() -> None:
    record = {
        "id": 11,
        "task_id": 7,
        "case_id": 3,
        "case_code": "C-3",
        "case_name": "用例三",
        "status": "FAIL",
        "pass_flag": False,
        "total_score": 42.0,
        "error_kind": "BUSINESS",
        "error_message": "boom",
        "manual_issue_type": "CASE",
        "manual_root_cause": "PROMPT",
        "attempt_no": 2,
        "attempt_count": 2,
        "case_version": 1,
        "turns_used": 2,
        "latency_ms": 123.4,
        "started_at": "2026-12-17T10:00:00",
        "finished_at": "2026-12-17T10:00:01",
        "marked_at": "2026-12-17T11:00:00",
        "retryable": True,
    }
    client = FakeClient(
        {
            ("GET", "/tasks/7/executions"): {"items": [record], "total": 1},
        }
    )
    mcp = _FakeMcp()
    tasks_tool.register(mcp, client)  # type: ignore[arg-type]
    result = await mcp.tools["get_task_failures"](
        task_id=7,
        include_borderline=False,
        include_retry_candidates=False,
        compact=True,
    )
    structured = getattr(result, "structuredContent", None) or {}
    assert structured["ok"] is True
    compact_item = structured["data"]["failed"][0]
    for key in (
        "id",
        "case_id",
        "case_code",
        "case_name",
        "status",
        "error_kind",
        "pass_flag",
        "total_score",
        "manual_issue_type",
    ):
        assert compact_item[key] == record[key], key
    assert compact_item["execution_id"] == record["id"]
    assert "fail_reason" not in compact_item
    assert "retryable" not in compact_item
    assert "error_message" not in compact_item

    # schema 白名单契约：除兼容别名 execution_id 外都必须是 CaseExecutionItem 真实字段
    allowed = set(CaseExecutionItem.model_fields) | {"execution_id"}
    assert set(compact_item) <= allowed
    assert set(tasks_tool._TASK_FAILURE_COMPACT_FIELDS) <= allowed
    assert "error_message" not in tasks_tool._TASK_FAILURE_COMPACT_FIELDS


# --------------------------------------------------------------------------- #
# A4-01：mask_secrets=False × 自带二次确认动作全矩阵无死循环
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_a4_01_telemetry_publish_to_domain_mask_false_merged_single_confirm() -> None:
    client = FakeClient(
        {
            ("GET", "/telemetry-providers/55/impact"): {
                "provider_id": 55,
                "affected_environments": 0,
            },
            ("POST", "/telemetry-providers/55/publish-to-domain"): {
                "id": 55,
                "scope": "DOMAIN",
            },
        }
    )
    with _mcp_actor(990411):
        first = await infra_tool.manage_telemetry_provider(
            client,
            action="publish_to_domain",
            provider_id=55,
            payload={"name": "shared"},
            mask_secrets=False,
        )
        assert first.data["confirm_required"] is True
        assert first.data["preview"]["mask_secrets"] is False
        assert first.data["preview"]["target"] == {
            "action": "publish_to_domain",
            "provider_id": 55,
        }
        assert "明文" in first.summary
        assert not any("publish-to-domain" in call[1] for call in client.calls)
        token = first.data["confirm_token"]

        # 篡改 payload 不可复用票据
        tampered = await infra_tool.manage_telemetry_provider(
            client,
            action="publish_to_domain",
            provider_id=55,
            payload={"name": "changed"},
            mask_secrets=False,
            confirm_token=token,
        )
        assert tampered.data["confirm_required"] is True
        assert not any("publish-to-domain" in call[1] for call in client.calls)

        fresh = await infra_tool.manage_telemetry_provider(
            client,
            action="publish_to_domain",
            provider_id=55,
            payload={"name": "shared"},
            mask_secrets=False,
        )
        # 单 token（无二次确认）完成：第二次不再返回 confirm_required
        confirmed = await infra_tool.manage_telemetry_provider(
            client,
            action="publish_to_domain",
            provider_id=55,
            payload={"name": "shared"},
            mask_secrets=False,
            confirm_token=fresh.data["confirm_token"],
        )
        assert confirmed.ok is True
        assert confirmed.data.get("confirm_required") is not True
        posts = [
            call
            for call in client.calls
            if call[0] == "POST"
            and call[1] == "/telemetry-providers/55/publish-to-domain"
        ]
        assert len(posts) == 1

        # mask_secrets=True 维持原有 L2 确认路径
        client.calls.clear()
        masked = await infra_tool.manage_telemetry_provider(
            client, action="publish_to_domain", provider_id=55, mask_secrets=True
        )
        assert masked.data["confirm_required"] is True
        executed = await infra_tool.manage_telemetry_provider(
            client,
            action="publish_to_domain",
            provider_id=55,
            mask_secrets=True,
            confirm_token=masked.data["confirm_token"],
        )
        assert executed.ok is True
        assert sum(1 for call in client.calls if call[0] == "POST") == 1


_CONFIRM_MATRIX = [
    (
        "manage_environment",
        "delete",
        {"env_id": 9, "mask_secrets": False},
        {("GET", "/environments/9/usage"): {"case_count": 0}},
        "DELETE",
        "/environments/9",
    ),
    (
        "manage_environment",
        "publish_to_domain",
        {"env_id": 9, "mask_secrets": False},
        {("GET", "/environments/9/usage"): {"case_count": 0}},
        "PUT",
        "/environments/9",
    ),
    (
        "manage_environment_variables_and_debug",
        "replace_variables",
        {
            "env_id": 9,
            "mask_secrets": False,
            "payload": {"variables": [{"key": "K", "value_plain": "SECRET"}]},
        },
        {("PUT", "/environments/9/variables"): [{"key": "K", "value_plain": "SECRET"}]},
        "PUT",
        "/environments/9/variables",
    ),
    (
        "manage_model",
        "delete",
        {"model_id": 4, "mask_secrets": False},
        {("GET", "/models/4"): {"id": 4}},
        "DELETE",
        "/models/4",
    ),
    (
        "manage_telemetry_provider",
        "delete",
        {"provider_id": 6, "mask_secrets": False},
        {("GET", "/telemetry-providers/6"): {"id": 6}},
        "DELETE",
        "/telemetry-providers/6",
    ),
    (
        "manage_telemetry_provider",
        "publish_to_domain",
        {"provider_id": 6, "mask_secrets": False},
        {
            ("GET", "/telemetry-providers/6/impact"): {"provider_id": 6},
            ("POST", "/telemetry-providers/6/publish-to-domain"): {"id": 6},
        },
        "POST",
        "/telemetry-providers/6/publish-to-domain",
    ),
    (
        "manage_telemetry_provider",
        "deprecate",
        {"provider_id": 6, "mask_secrets": False},
        {
            ("GET", "/telemetry-providers/6/impact"): {"provider_id": 6},
            ("POST", "/telemetry-providers/6/deprecate"): {"id": 6},
        },
        "POST",
        "/telemetry-providers/6/deprecate",
    ),
]


async def _invoke_mask_tool(
    tool_name: str, client: FakeClient, action: str, kwargs: dict[str, Any]
) -> Any:
    if tool_name == "manage_environment":
        return await infra_tool.manage_environment(client, action=action, **kwargs)
    if tool_name == "manage_environment_variables_and_debug":
        return await infra_tool.environment_variables_and_debug(
            client, action=action, **kwargs
        )
    if tool_name == "manage_model":
        return await infra_tool.manage_model(client, action=action, **kwargs)
    if tool_name == "manage_telemetry_provider":
        return await infra_tool.manage_telemetry_provider(client, action=action, **kwargs)
    raise AssertionError(tool_name)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool_name,action,kwargs,responses,write_method,write_path", _CONFIRM_MATRIX
)
async def test_a4_01_mask_secrets_false_confirm_matrix_single_token(
    tool_name: str,
    action: str,
    kwargs: dict[str, Any],
    responses: dict[tuple[str, str], Any],
    write_method: str,
    write_path: str,
) -> None:
    client = FakeClient(responses)
    with _mcp_actor(990412):
        first = await _invoke_mask_tool(tool_name, client, action, kwargs)
        assert first.ok is True
        assert first.data["confirm_required"] is True
        token = first.data["confirm_token"]
        assert not any(
            call[0] == write_method and call[1] == write_path for call in client.calls
        )

        # 携带同一 token + 相同参数必须直接执行，绝不再返回第二层确认
        second = await _invoke_mask_tool(
            tool_name,
            client,
            action,
            {**kwargs, "confirm_token": token},
        )
        assert second.ok is True, (tool_name, action, second.error)
        assert second.data.get("confirm_required") is not True, (tool_name, action)
        writes = [
            call
            for call in client.calls
            if call[0] == write_method and call[1] == write_path
        ]
        assert len(writes) == 1, (tool_name, action, writes)


# --------------------------------------------------------------------------- #
# A4-05：文档推荐只读 scopes 补齐 stats:read
# --------------------------------------------------------------------------- #
def test_a4_05_docs_recommend_stats_read_for_readonly_scopes() -> None:
    guide = DOCS_GUIDE.read_text(encoding="utf-8")
    arch = DOCS_ARCH.read_text(encoding="utf-8")
    expected = "notification:read, dashboard:read, stats:read, task:read, execution:read, case:read"
    assert expected in guide
    assert expected in arch
    assert "get_dashboard_overview" in guide and "stats:read" in arch


# --------------------------------------------------------------------------- #
# A4-06：tools/list 按读权限 scope 精确裁剪 + 全 42 工具矩阵
# --------------------------------------------------------------------------- #
def test_a4_06_tool_requirement_tables_cover_all_42_tools() -> None:
    read_tools = set(_READ_TOOL_REQUIREMENTS)
    write_tools = set(_WRITE_TOOL_REQUIREMENTS)
    assert read_tools.isdisjoint(write_tools)
    assert read_tools | write_tools == set(ALL_TOOL_NAMES)
    assert _WRITE_TOOL_REQUIREMENTS["manage_prompt"] == (
        "prompt:write",
        "prompt:rollback",
    )

    # 开发兼容模式（无 scope 类型）保持全量
    tools = [SimpleNamespace(name=name) for name in ALL_TOOL_NAMES]
    assert len(filter_tools_for_token(tools)) == 42

    # 观察 #4：受限令牌下未登记工具 fail-closed 隐藏
    future_tools = [SimpleNamespace(name="future_unregistered_tool")]
    scope_token = mcp_token_scope_type_var.set("USER")
    scopes_token = mcp_scopes_var.set(frozenset({"task:read"}))
    try:
        assert filter_tools_for_token(future_tools) == []
    finally:
        mcp_scopes_var.reset(scopes_token)
        mcp_token_scope_type_var.reset(scope_token)

    # 每个单 scope 读工具：满足即见、缺失即隐藏
    for tool_name, requirement in _READ_TOOL_REQUIREMENTS.items():
        if isinstance(requirement, str):
            assert tool_name in _visible({requirement}), tool_name
            assert tool_name not in _visible(set()), tool_name
        elif requirement is None:
            assert tool_name in _visible(set()), tool_name
        elif all(isinstance(item, str) for item in requirement):
            assert tool_name in _visible(set(requirement)), tool_name
            for single in requirement:
                assert tool_name not in _visible({single}), (tool_name, single)
        else:
            for group in requirement:
                assert tool_name in _visible(set(group)), (tool_name, group)
            assert tool_name not in _visible(set()), tool_name

    # 文档推荐只读 scopes 的可见闭环
    recommended = {
        "notification:read",
        "dashboard:read",
        "stats:read",
        "task:read",
        "execution:read",
        "case:read",
    }
    visible = _visible(recommended)
    assert {
        "get_dashboard_overview",
        "compare_environments",
        "get_fact_stats",
        "get_my_context",
        "list_notifications",
        "manage_notifications",
        "search_cases",
        "get_case_detail",
        "get_case_revisions",
        "get_case_trend_and_compare",
        "list_tasks",
        "get_task_progress",
        "get_task_failures",
        "list_executions",
        "get_execution_trace",
        "get_execution_raw_excerpt",
        "get_task_failure_summary",
    } <= visible
    assert not (
        visible
        & {
            "manage_case",
            "manage_case_governance",
            "manage_case_flow",
            "create_task",
            "control_task",
            "manage_prompt",
            "manage_environment",
            "manage_model",
            "manage_telemetry_provider",
            "manage_approvals",
            "manage_access_and_audit",
            "manage_ops_workers",
            "manage_maintenance",
            "export_results",
            "get_task_export_info",
        }
    )

    # dashboard_overview 必须同时具备 execution:read + stats:read
    assert "get_dashboard_overview" in _visible({"execution:read", "stats:read"})
    assert "get_dashboard_overview" not in _visible({"execution:read"})
    assert "get_dashboard_overview" not in _visible({"stats:read"})
    assert "get_fact_stats" not in _visible({"execution:read"})

    # 导出工具按真实多权限组合裁剪
    assert "get_task_export_info" in _visible({"task:read", "task:export"})
    assert "get_task_export_info" not in _visible({"task:read"})
    assert "get_task_export_info" not in _visible({"task:export"})
    for group in (
        {"task:read", "task:export"},
        {"case:read", "case:export"},
        {"case:read", "execution:export"},
    ):
        assert "export_results" in _visible(group), group
    assert "export_results" not in _visible({"case:read"})
    assert "export_results" not in _visible({"case:export"})

    # 只持 write scope 时对应写工具可见；混合工具不因缺读 scope 被误藏
    assert "manage_prompt" in _visible({"prompt:write"})
    assert "manage_prompt" in _visible({"prompt:rollback"})
    assert "manage_prompt" not in _visible({"prompt:read"})
    assert "manage_case_flow" in _visible({"case:update"})

    # GLOBAL 令牌同样按 scopes 裁剪读工具，同时保留平台专属工具资格
    global_visible = _visible(
        {"execution:read", "stats:read", "ops:workers:read"}, scope_type="GLOBAL"
    )
    assert "get_dashboard_overview" in global_visible
    assert "manage_ops_workers" in global_visible
    assert "get_dashboard_overview" not in _visible(
        {"execution:read"}, scope_type="GLOBAL"
    )


# --------------------------------------------------------------------------- #
# A4-07：ignore_upstream 预览 GET /cases/{id} 403 优雅降级
# --------------------------------------------------------------------------- #
class _ForbiddenCaseClient(FakeClient):
    async def request_json(self, method: str, path: str, **kwargs: Any) -> Any:
        self.calls.append(
            (method.upper(), path, {"params": kwargs.get("params"), "json": kwargs.get("json_body")})
        )
        if method.upper() == "GET" and path == "/cases/77":
            raise BackendError(403, "FORBIDDEN", "没有执行该操作的权限")
        return self.responses.get((method.upper(), path), {"ok": True})


@pytest.mark.asyncio
async def test_a4_07_ignore_upstream_preview_degrades_when_case_read_forbidden() -> None:
    client = _ForbiddenCaseClient(
        {
            ("GET", "/case-flow/cases/77/upstream-diff"): {
                "dev_case_id": 77,
                "dev_case_code": "DEV-CASE-77",
                "upstream_case_id": 88,
                "local_version": 2,
                "upstream_version": 3,
                "total": 1,
                "changes": [{"path": "query"}],
            },
            ("POST", "/case-flow/cases/77/ignore-upstream"): {
                "dev_case_id": 77,
                "ignored_upstream_version": 3,
            },
        }
    )
    with _mcp_actor(990431):
        first = await manage_case_flow_impl(
            client, action="ignore_upstream", case_id=77
        )
        assert first.data["confirm_required"] is True
        preview = first.data["preview"]
        assert preview["action"] == "ignore_upstream"
        assert preview["case_id"] == 77
        assert preview["case"]["id"] == 77
        assert preview["case"]["code"] == "DEV-CASE-77"
        assert preview["case"]["degraded"] is True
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
            call[0] == "POST" and call[1] == "/case-flow/cases/77/ignore-upstream"
            for call in client.calls
        )


# --------------------------------------------------------------------------- #
# A4-08：get_task_failure_summary 提示默认为 .jsonl
# --------------------------------------------------------------------------- #
class _FailureSummaryClient:
    async def request_json(self, method: str, path: str, **kwargs: Any) -> Any:
        return {
            "task_id": 7,
            "total": 2,
            "failed": 1,
            "pass_rate": 50.0,
            "top_failed_cases": [{"case_id": 1}],
        }


@pytest.mark.asyncio
async def test_a4_08_failure_summary_hint_reflects_default_jsonl() -> None:
    result = await executions_tool.task_failure_summary(
        _FailureSummaryClient(), task_id=7
    )
    hints = "\n".join(result.hints or [])
    assert ".jsonl" in hints
    assert "compress='gzip'" in hints
    assert "裁剪后的 .jsonl.gz" not in hints


# --------------------------------------------------------------------------- #
# A2-07：manage_prompt(action="rollback") 两阶段确认 + prompt:rollback 可见性
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_a2_07_manage_prompt_rollback_two_phase_and_contract() -> None:
    client = FakeClient(
        {
            ("POST", "/prompts/2/rollback"): {
                "id": 2,
                "code": "P-2",
                "current_version": 4,
            }
        }
    )
    with _mcp_actor(990427):
        with pytest.raises(BackendError) as missing_version:
            await infra_tool.manage_prompt(client, action="rollback", template_id=2)
        assert missing_version.value.status_code == 422

        first = await infra_tool.manage_prompt(
            client,
            action="rollback",
            template_id=2,
            version=1,
            payload={"note": "回退到稳定版"},
        )
        assert first.data["confirm_required"] is True
        assert first.data["preview"]["action"] == "rollback"
        assert first.data["preview"]["target_version"] == 1
        assert not any(call[0] == "POST" for call in client.calls)
        token = first.data["confirm_token"]

        tampered = await infra_tool.manage_prompt(
            client,
            action="rollback",
            template_id=2,
            version=2,
            payload={"note": "回退到稳定版"},
            confirm_token=token,
        )
        assert tampered.data["confirm_required"] is True
        assert not any(call[0] == "POST" for call in client.calls)

        fresh = await infra_tool.manage_prompt(
            client,
            action="rollback",
            template_id=2,
            version=1,
            payload={"note": "回退到稳定版"},
        )
        confirmed = await infra_tool.manage_prompt(
            client,
            action="rollback",
            template_id=2,
            version=1,
            payload={"note": "回退到稳定版"},
            confirm_token=fresh.data["confirm_token"],
        )
        assert confirmed.ok is True
        posts = [call for call in client.calls if call[0] == "POST"]
        assert len(posts) == 1
        assert posts[0][1] == "/prompts/2/rollback"
        assert posts[0][2]["json"] == {
            "target_version": 1,
            "changelog": "回退到稳定版",
        }

        # 工具 Literal 与权限映射契约
        assert _WRITE_TOOL_REQUIREMENTS["manage_prompt"] == (
            "prompt:write",
            "prompt:rollback",
        )
        assert "manage_prompt" in _visible({"prompt:rollback"})

        # 文档同步声明 rollback 两阶段确认与权限
        assert "prompt:rollback" in DOCS_ARCH.read_text(encoding="utf-8")
        assert "rollback" in DOCS_GUIDE.read_text(encoding="utf-8")
