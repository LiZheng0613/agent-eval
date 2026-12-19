"""Committer signoff 终审修复回归：覆盖 P0/P1/P2/P3 关键不变量。"""

from __future__ import annotations

from io import BytesIO
from typing import Any

import pytest
from openpyxl import Workbook

from agent_eval.mcp.client import BackendError
from agent_eval.mcp.tools import infra as infra_tool
from agent_eval.models.approval import ApprovalRequest
from agent_eval.services.adapter.target_api import EnvContext, TargetApiAdapter
from agent_eval.services.grading.matchers import (
    _canonical_dates,
    match_banned,
    match_fact,
)
from agent_eval.services.grading.normalize import contains_any_unnegated
from agent_eval.services.io.excel import parse_excel


# --------------------------------------------------------------------------- #
# P0-01：候选单 resource_id 不得被当作 TestCase.id
# --------------------------------------------------------------------------- #
def test_p0_01_approval_source_case_id_distinguishes_candidate() -> None:
    candidate_row = ApprovalRequest(
        kind="CASE_TRANSFER",
        category="CASE",
        status="PENDING",
        target_scope="PROJECT",
        resource_type="case_candidate",
        resource_id=77,
        title="坏例转交",
        detail_json={"source_candidate_id": 77},
    )
    assert candidate_row.source_case_id is None
    assert candidate_row.source_candidate_id == 77
    assert candidate_row.resource_id == 77

    case_row = ApprovalRequest(
        kind="CASE_TRANSFER",
        category="CASE",
        status="PENDING",
        target_scope="PROJECT",
        resource_type="test_case",
        resource_id=88,
        title="用例流转",
    )
    assert case_row.source_case_id == 88


# --------------------------------------------------------------------------- #
# P2-01：已审批用例改非 APPROVED 需要 case:review 权限
# --------------------------------------------------------------------------- #
def test_p2_01_approved_to_not_required_requires_review_permission() -> None:
    from agent_eval.api.v1.cases import _enforce_case_workflow_rbac
    from agent_eval.core.context import CurrentUser
    from agent_eval.core.exceptions import ForbiddenError
    from agent_eval.models.test_case import TestCase

    case = TestCase(
        project_id=1,
        code="C-1",
        name="n",
        case_type="SINGLE",
        query="q",
        review_status="APPROVED",
        dataset_version="v9",
        lineage_key="1" * 32,
    )
    no_review_user = CurrentUser(
        id=9,
        username="editor",
        display_name="Editor",
        roles=frozenset({"PROJECT_RUNNER"}),
        permissions=frozenset({"case:update"}),
        is_admin=False,
    )
    with pytest.raises(ForbiddenError, match="case:review"):
        _enforce_case_workflow_rbac(
            no_review_user,
            {"review_status": "NOT_REQUIRED"},
            existing=case,
        )


# --------------------------------------------------------------------------- #
# P1-01：FOR UPDATE + populate_existing 必须消费 Result 才会刷新 ORM 对象
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_p1_01_lock_user_rows_consumes_result() -> None:
    from agent_eval.services.auth.service import _lock_user_rows_for_update

    class _Result:
        def __init__(self) -> None:
            self.consumed = False

        def scalars(self) -> _Result:
            return self

        def all(self) -> list[Any]:
            self.consumed = True
            return []

    class _Session:
        def __init__(self) -> None:
            self.result = _Result()
            self.statement: Any = None

        async def execute(self, statement: Any) -> _Result:
            self.statement = statement
            return self.result

    db = _Session()
    await _lock_user_rows_for_update(db, [19])  # type: ignore[arg-type]
    assert db.result.consumed is True


# --------------------------------------------------------------------------- #
# P1-02：判分归一化回退只剥离破折号，且不对含 ASCII 数字/字母目标拼接
# --------------------------------------------------------------------------- #
def test_p1_02_contains_any_unnegated_keeps_decimal_and_hyphen_semantics() -> None:
    assert contains_any_unnegated("1.0元", ["10元"]) is None
    assert contains_any_unnegated("实付10.0元", ["100元"]) is None
    assert contains_any_unnegated("-10元", ["10元"]) is None
    assert contains_any_unnegated("1-0元", ["10元"]) is None
    assert contains_any_unnegated("含－税", ["含税"]) == "含税"
    assert contains_any_unnegated("含-税", ["含税"]) == "含税"


# --------------------------------------------------------------------------- #
# R-01：负号守卫仅拒绝真正的一元负号，范围/日期/编号中的正数正常命中
# --------------------------------------------------------------------------- #
def test_r01_contains_any_unnegated_distinguishes_unary_negative_from_range() -> None:
    assert contains_any_unnegated("10-20元", ["20元"]) == "20元"
    assert contains_any_unnegated("10 - 20元", ["20元"]) == "20元"
    assert contains_any_unnegated("1,000-2,000元", ["2,000元"]) == "2,000元"
    assert contains_any_unnegated("2025-03-10", ["10"]) == "10"
    assert contains_any_unnegated("10-20", ["20"]) == "20"
    assert contains_any_unnegated("SKU-10", ["10"]) == "10"

    assert contains_any_unnegated("-10元", ["10元"]) is None
    assert contains_any_unnegated("答案-10元", ["10元"]) is None
    assert contains_any_unnegated("(-10元)", ["10元"]) is None
    assert contains_any_unnegated("1.0元", ["10元"]) is None
    assert contains_any_unnegated("含－税", ["含税"]) == "含税"


# --------------------------------------------------------------------------- #
# P2-05：中文日期 号 / 非法月日不得生成假日期命中
# --------------------------------------------------------------------------- #
def test_p2_05_canonical_dates_reject_malformed_and_invalid_calendar_dates() -> None:
    assert _canonical_dates("2025年3月051号") == set()
    assert _canonical_dates("2025年3月51日") == set()
    assert _canonical_dates("2025年2月30日") == set()
    assert _canonical_dates("2025年13月5日") == set()
    assert _canonical_dates("2025-13-05") == set()
    assert _canonical_dates("2025年3月5日") == {"2025-03-05", "2025-03"}
    assert _canonical_dates("2025年3月5号") == {"2025-03-05", "2025-03"}
    assert _canonical_dates("2025/3/5") == {"2025-03-05", "2025-03"}
    assert _canonical_dates("2025-03") == {"2025-03"}
    assert _canonical_dates("2025年3月100元") == {"2025-03"}

    from agent_eval.schemas.case import FactAtom

    date_fact = FactAtom(id="d", kind="date", value="2025-03")
    assert match_fact(date_fact, "2025年3月051号", []).passed is False
    assert match_fact(date_fact, "2025年3月51日", []).passed is False
    assert match_banned(date_fact, "2025年3月051号") is None
    assert match_banned(date_fact, "2025年3月51日") is None


# --------------------------------------------------------------------------- #
# P2-03：Excel 解析保留自定义字段空单元格为显式 None
# --------------------------------------------------------------------------- #
def test_p2_03_parse_excel_preserves_blank_custom_field_cells_as_none() -> None:
    wb = Workbook()
    ws = wb.active
    ws.append(["用例编号", "用例类型(SINGLE/STATIC_MULTI/DYNAMIC_MULTI)", "归档字段"])
    ws.append(["C-1", "SINGLE", None])
    buffer = BytesIO()
    wb.save(buffer)
    wb.close()

    records = parse_excel(
        buffer.getvalue(), [{"key": "archived", "label": "归档字段"}]
    )
    assert len(records) == 1
    assert "custom:archived" in records[0]
    assert records[0]["custom:archived"] is None


# --------------------------------------------------------------------------- #
# P2-09：多步 pre_hooks 共享同一 request_id / 时间戳
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_p2_09_pre_hooks_share_single_runtime_defaults() -> None:
    env = EnvContext(
        id=None,
        base_url="http://127.0.0.1:8002",
        health_path="/health",
        api_method="POST",
        api_path="/chat",
        headers_template=None,
        body_template={"query": "{{query}}"},
        is_stream=False,
        extractors=None,
        pre_hook=None,
        timeout_seconds=5.0,
        verify_ssl=False,
        pre_hooks=[
            {"step_id": "s1", "method": "POST", "path": "/login"},
            {"step_id": "s2", "method": "POST", "path": "/session"},
        ],
    )
    adapter = TargetApiAdapter(env)
    seen: list[dict[str, Any]] = []

    async def fake_step(
        _client: Any,
        _step: dict[str, Any],
        variables: dict[str, Any],
        *,
        index: int,
    ) -> None:
        assert index in {1, 2}
        seen.append(dict(variables))

    adapter._run_pre_hook_step = fake_step  # type: ignore[method-assign]
    await adapter._ensure_token(
        object(),  # type: ignore[arg-type]
        runtime_core={"query": "q", "timestamp_iso": "fixed"},
        runtime_defaults=None,
    )
    assert len(seen) == 2
    assert seen[0]["request_id"] == seen[1]["request_id"]
    assert seen[0]["request_id_hex"] == seen[1]["request_id_hex"]
    assert seen[0]["timestamp_s"] == seen[1]["timestamp_s"]
    assert seen[0]["timestamp_ms"] == seen[1]["timestamp_ms"]
    assert seen[0]["date"] == seen[1]["date"]
    assert seen[0]["datetime"] == seen[1]["datetime"]


# --------------------------------------------------------------------------- #
# P2-06：Prompt 版本发布由端点精确失效缓存，中间件不得二次全层级 bump
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_p2_06_prompt_version_middleware_skips_global_l2_bump(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from starlette.requests import Request
    from starlette.responses import JSONResponse

    import agent_eval.main as main_module

    invalidated: list[str] = []

    async def fake_invalidate() -> None:
        invalidated.append("bump")

    monkeypatch.setattr(main_module, "invalidate_current_l2_cache", fake_invalidate)

    async def call_next(_req: Request) -> JSONResponse:
        return JSONResponse({"ok": True}, status_code=200)

    for path in (
        "/api/v1/prompts/12/versions",
        "/api/v1/prompts/12/rollback",
    ):
        request = Request(
            {
                "type": "http",
                "method": "POST",
                "path": path,
                "headers": [],
                "query_string": b"",
            }
        )
        response = await main_module.l2_asset_cache_invalidation_middleware(
            request, call_next
        )
        assert response.status_code == 200
    assert invalidated == []


# --------------------------------------------------------------------------- #
# P3-03：MCP preview / debug_chat 在 unmask 确认前校验 payload
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["preview", "debug_chat"])
async def test_p3_03_mcp_preview_and_debug_chat_validate_payload_before_unmask(
    action: str,
) -> None:
    from test_arch007_mcp import FakeClient

    client = FakeClient()
    with pytest.raises(BackendError) as exc:
        await infra_tool.environment_variables_and_debug(
            client,  # type: ignore[arg-type]
            action=action,
            env_id=5,
            payload=None,
            mask_secrets=False,
        )
    assert exc.value.status_code == 422
    assert client.calls == []

    with pytest.raises(BackendError):
        await infra_tool.environment_variables_and_debug(
            client,  # type: ignore[arg-type]
            action=action,
            env_id=5,
            payload={},
            mask_secrets=False,
        )
    assert client.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["preview", "debug_chat"])
@pytest.mark.parametrize(
    "payload",
    [
        {"foo": 1},
        {"case_id": None},
        {"case_id": 0},
        {"case_id": True},
        {"case_id": "1"},
    ],
)
async def test_r05_mcp_preview_and_debug_chat_validate_case_id_before_unmask(
    action: str,
    payload: dict[str, Any],
) -> None:
    from test_arch007_mcp import FakeClient

    client = FakeClient()
    with pytest.raises(BackendError) as exc:
        await infra_tool.environment_variables_and_debug(
            client,  # type: ignore[arg-type]
            action=action,
            env_id=5,
            payload=payload,
            mask_secrets=False,
        )
    assert exc.value.status_code == 422
    assert client.calls == []


def test_r02_triage_write_scope_normalizes_tz_and_validates_range() -> None:
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from pydantic import ValidationError as PydanticValidationError

    from agent_eval.core.schedule_time import normalize_local
    from agent_eval.schemas.triage import TriageBulkIn, TriageUpdateIn
    from agent_eval.services.triage.service import (
        _execution_in_time_window,
        _resolve_write_scope,
    )

    aware_since = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)
    aware_until = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
    expected_since = normalize_local(aware_since)
    expected_until = normalize_local(aware_until)
    assert expected_since is not None and expected_since.tzinfo is None
    assert expected_until is not None and expected_until.tzinfo is None

    upd = TriageUpdateIn.model_validate(
        {
            "stage": "IN_PROGRESS",
            "version": 1,
            "since": "2026-12-18T10:00:00Z",
            "until": "2026-12-18T12:00:00Z",
            "environment_id": 0,
        }
    )
    assert upd.since == expected_since and upd.since.tzinfo is None
    assert upd.until == expected_until and upd.until.tzinfo is None
    env_id, since, until = _resolve_write_scope(upd)
    assert env_id == 0 and since == expected_since and until == expected_until
    assert _execution_in_time_window(
        SimpleNamespace(finished_at=expected_since), since, until
    )

    bulk = TriageBulkIn.model_validate(
        {
            "execution_ids": [1],
            "action": "progress",
            "range": "24h",
            "since": "2026-12-18T10:00:00Z",
        }
    )
    assert bulk.range_key == "24h"
    assert bulk.since == expected_since and bulk.since.tzinfo is None

    with pytest.raises(PydanticValidationError):
        TriageUpdateIn.model_validate({"stage": "IN_PROGRESS", "version": 1, "range": "1d"})

    with pytest.raises(PydanticValidationError):
        TriageBulkIn.model_validate({"execution_ids": [1], "action": "progress", "range": "99d"})

    with pytest.raises(PydanticValidationError):
        TriageUpdateIn.model_validate({"stage": "IN_PROGRESS", "version": 1, "environment_id": -1})


def test_e04_triage_summary_exposes_resolved_window_bounds() -> None:
    from datetime import datetime

    from agent_eval.schemas.triage import TriageStageCounts, TriageSummaryOut

    base = {
        "task_id": 1,
        "total": 0,
        "counts": TriageStageCounts(),
        "closed": 0,
        "closure_rate": 0.0,
        "overdue": 0,
        "auto_assigned": 0,
        "unassigned": 0,
    }
    unbounded = TriageSummaryOut(**base)
    assert unbounded.window_since is None
    assert unbounded.window_until is None

    since = datetime(2026, 12, 18, 0, 0, 0)
    until = datetime(2026, 12, 19, 0, 0, 0)
    bounded = TriageSummaryOut(**base, window_since=since, window_until=until)
    assert bounded.window_since == since
    assert bounded.window_until == until

