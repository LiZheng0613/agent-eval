"""R2-WP03 后端回归：Telemetry 绑定、判分、SSE、大报文、模板、运行期契约与清理/重拉守卫。"""

from __future__ import annotations

import json
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from agent_eval.api.v1.environments import (
    _assert_telemetry_provider_bindable,
    _has_path_credentials,
    _has_path_field_credentials,
)
from agent_eval.core.exceptions import TargetApiError, ValidationError
from agent_eval.schemas.case import FactAtom
from agent_eval.services.adapter import extractor as extractor_module
from agent_eval.services.adapter.extraction import ExtractionContext
from agent_eval.services.adapter.sse import MAX_SSE_LINE_BYTES, consume_sse
from agent_eval.services.adapter.target_api import EnvContext, TargetApiAdapter
from agent_eval.services.grading.answer_grader import grade_answer
from agent_eval.services.grading.behavior import partial_required_facts_unmatched
from agent_eval.services.grading.matchers import match_fact
from agent_eval.services.grading.normalize import contains_any_unnegated
from agent_eval.services.maintenance.cleanup import (
    CATEGORY_EXECUTION,
    CATEGORY_TASK,
    CleanupService,
)
from agent_eval.services.maintenance.retention import RetentionPolicy
from agent_eval.services.storage.trace_store import TraceStorageError, trace_store
from agent_eval.services.telemetry import scheduler as telemetry_scheduler
from agent_eval.services.telemetry.refresh_guard import (
    RUNTIME_SECRETS_PRESENT_REASON,
    telemetry_refresh_block_reason,
)
from agent_eval.services.telemetry.runner import TelemetryCollectResult
from agent_eval.services.templating.engine import (
    render_extraction_template,
    render_text,
    validate_jinja_template,
)

pytestmark = pytest.mark.asyncio


# --------------------------------------------------------------------------- #
# 测试辅助
# --------------------------------------------------------------------------- #
class _SseResponse:
    encoding = "utf-8"

    def __init__(self, chunks: list[bytes]):
        self._chunks = chunks

    async def aiter_bytes(self):
        for chunk in self._chunks:
            yield chunk


# --------------------------------------------------------------------------- #
# R2-A48：Telemetry Provider 绑定实体查询
# --------------------------------------------------------------------------- #
class _ProviderEntity:
    def __init__(self, *, is_active: bool = True, deprecated_at: Any = None) -> None:
        self.id = 7
        self.is_active = is_active
        self.deprecated_at = deprecated_at


class _FakeBindDB:
    def __init__(self, provider: Any) -> None:
        self.provider = provider

    async def scalar(self, _stmt: Any) -> Any:
        return self.provider


async def test_a48_provider_bind_entity_validation() -> None:
    await _assert_telemetry_provider_bindable(_FakeBindDB(_ProviderEntity()), 7)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        await _assert_telemetry_provider_bindable(_FakeBindDB(None), 7)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        await _assert_telemetry_provider_bindable(
            _FakeBindDB(_ProviderEntity(is_active=False)), 7  # type: ignore[arg-type]
        )
    with pytest.raises(ValidationError):
        await _assert_telemetry_provider_bindable(
            _FakeBindDB(_ProviderEntity(deprecated_at="2026-01-01")), 7  # type: ignore[arg-type]
        )


# --------------------------------------------------------------------------- #
# R2-A21 / R2-D11：.reason 集合值别名与否定前缀守卫
# --------------------------------------------------------------------------- #
def _reason_snapshot() -> dict[str, Any]:
    return {
        "grading_mode": "ANSWER_CONTRACT",
        "input_type": "UNDERSPECIFIED",
        "as_of": "2026-10",
        "answer_envelope": {
            "must": [
                {
                    "id": "bill_total",
                    "kind": "scalar",
                    "label": "账单总额",
                    "value": 268.5,
                    "unit": "CNY",
                }
            ],
            "may": [],
            "must_not": [],
            "extras_policy": "lenient",
        },
        "response_contract": {
            "allowed": ["clarify", "answer_with_assumption"],
            "clarify": {"must_ask_slot": ["time_range"], "must_not_assert": ["amount"]},
            "answer_with_assumption": {
                "must_state_assumption": True,
                "scenarios": [
                    {"assumption": "按当前账期", "must": {"bill_total": "268.5元（含税）"}}
                ],
            },
        },
    }


async def _grade_reason(answer: str) -> Any:
    return await grade_answer(
        snapshot=_reason_snapshot(),
        turn_records=[{"query": "账单多少？", "final_answer": answer}],
    )


async def test_a21_reason_missing_fails_and_correct_reason_passes() -> None:
    missing = await _grade_reason("按当前账期口径，账单总额是 268.5 元。")
    assert missing.passed is False
    assert missing.gates["facts"] is False

    correct = await _grade_reason("按当前账期口径，账单总额是 268.5 元（含税）。")
    assert correct.passed is True, correct.to_dict()
    assert correct.gates["facts"] is True


async def test_a21_only_parent_id_does_not_satisfy_reason() -> None:
    grading = await _grade_reason("按当前账期口径，bill_total 是 268.5 元。")
    assert grading.passed is False
    assert grading.gates["facts"] is False


def test_a21_reason_set_aliases_separated_from_value_candidates() -> None:
    fact = FactAtom(
        id="bill_total.reason",
        kind="set",
        values=["（含税）"],
        aliases=["账单总额", "bill_total"],
        value_aliases=[],
        require_name=True,
    )
    assert match_fact(fact, "账单总额是 268.5 元。", []).passed is False
    assert match_fact(fact, "账单总额是 268.5 元（含税）。", []).passed is True


async def test_a21_legacy_numeric_value_still_passes() -> None:
    snapshot = _reason_snapshot()
    snapshot["response_contract"]["answer_with_assumption"]["scenarios"] = [
        {"assumption": "按当前账期", "must": {"bill_total": "268.5元"}}
    ]
    grading = await grade_answer(
        snapshot=snapshot,
        turn_records=[
            {
                "query": "账单多少？",
                "final_answer": "按当前账期口径，账单总额是 268.5 元。",
            }
        ],
    )
    assert grading.passed is True, grading.to_dict()


async def test_d11_negation_prefix_blocks_reason_substring_match() -> None:
    assert contains_any_unnegated("268.5 元（不含税）", ["含税"]) is None
    assert contains_any_unnegated("268.5 元（含税）", ["含税"]) == "含税"
    negative = await _grade_reason("按当前账期口径，账单总额是 268.5 元（不含税）。")
    assert negative.passed is False
    assert negative.gates["facts"] is False
    positive = await _grade_reason("按当前账期口径，账单总额是 268.5 元（含税）。")
    assert positive.passed is True, positive.to_dict()


# --------------------------------------------------------------------------- #
# R2-A22：多场景同值不同名按名称绑定/tie-breaker 选择
# --------------------------------------------------------------------------- #
def _multi_scenario_snapshot(reverse: bool = False) -> dict[str, Any]:
    scenarios = [
        {"assumption": "假设为本月账单", "must": {"bill_total": "100元"}},
        {"assumption": "假设为退款口径", "must": {"refund_total": "100元"}},
    ]
    if reverse:
        scenarios.reverse()
    return {
        "grading_mode": "ANSWER_CONTRACT",
        "input_type": "UNDERSPECIFIED",
        "as_of": "2026-10",
        "answer_envelope": {
            "must": [
                {
                    "id": "bill_total",
                    "kind": "scalar",
                    "label": "账单总额",
                    "value": 100,
                    "unit": "CNY",
                },
                {
                    "id": "refund_total",
                    "kind": "scalar",
                    "label": "退款金额",
                    "value": 100,
                    "unit": "CNY",
                },
            ],
            "may": [],
            "must_not": [],
            "extras_policy": "lenient",
        },
        "response_contract": {
            "allowed": ["clarify", "answer_with_assumption"],
            "clarify": {"must_ask_slot": ["time_range"]},
            "answer_with_assumption": {
                "must_state_assumption": True,
                "scenarios": scenarios,
            },
        },
    }


async def test_a22_equal_value_different_name_scenarios_bind_correctly() -> None:
    for reverse in (False, True):
        snapshot = _multi_scenario_snapshot(reverse=reverse)
        bill = await grade_answer(
            snapshot=snapshot,
            turn_records=[
                {
                    "query": "多少？",
                    "final_answer": "按假设为本月账单口径，账单总额是 100 元。",
                }
            ],
        )
        assert bill.passed is True, (reverse, bill.to_dict())
        assert bill.behavior.matched_scenario == "假设为本月账单"

        refund = await grade_answer(
            snapshot=snapshot,
            turn_records=[
                {
                    "query": "多少？",
                    "final_answer": "按假设为退款口径，退款金额是 100 元。",
                }
            ],
        )
        assert refund.passed is True, (reverse, refund.to_dict())
        assert refund.behavior.matched_scenario == "假设为退款口径"


async def test_a22_wrong_name_same_value_fails() -> None:
    grading = await grade_answer(
        snapshot=_multi_scenario_snapshot(),
        turn_records=[
            {
                "query": "多少？",
                "final_answer": "按假设为退款口径，税额是 100 元。",
            }
        ],
    )
    assert grading.passed is False
    assert grading.gates["facts"] is False


# --------------------------------------------------------------------------- #
# R2-A23：环境源站变更守卫路径字段凭据扫描
# --------------------------------------------------------------------------- #
def test_a23_path_credential_detection() -> None:
    assert _has_path_credentials("/chat?api_key=SUPERSECRET123") is True
    assert _has_path_credentials("/chat?access_token=SUPERSECRET123") is True
    assert _has_path_credentials("/chat#access_token=SUPERSECRET123") is True
    assert _has_path_credentials("/chat?token=***") is True
    assert _has_path_credentials("/chat?q={{secret}}") is True
    assert _has_path_credentials("/chat") is False
    assert _has_path_credentials("/chat?page=1") is False
    assert _has_path_credentials("/v1/chat?userid=u_alice") is False

    assert _has_path_field_credentials("/chat", "/health", None, None) is False
    assert (
        _has_path_field_credentials("/chat?api_key=SUPERSECRET123", "/health", None, None)
        is True
    )
    assert (
        _has_path_field_credentials("/chat", "/health?token=x", None, None) is True
    )
    assert (
        _has_path_field_credentials(
            "/chat", "/health", {"path": "/auth/token?api_key=x"}, None
        )
        is True
    )
    assert (
        _has_path_field_credentials(
            "/chat",
            "/health",
            None,
            [{"step_id": "s1", "path": "/auth?q={{secret}}"}],
        )
        is True
    )


# --------------------------------------------------------------------------- #
# R2-A24 / A28 / D09：SSE 行结束符、多 data 行、畸形/截断 JSON 帧
# --------------------------------------------------------------------------- #
async def test_a24_sse_supports_cr_crlf_and_split_chunks() -> None:
    cr = (
        b'data: {"choices":[{"delta":{"content":"A"}}]}\r\r'
        b'data: {"choices":[{"delta":{"content":"B"}}]}\r\r'
    )
    result = await consume_sse(_SseResponse([cr]), time.perf_counter())
    assert result.content == "AB"
    assert result.total_frames == 2
    assert result.malformed_frames == 0

    frame_a = b'data: {"choices":[{"delta":{"content":"A"}}]}\r\n\r\n'
    frame_b = b'data: {"choices":[{"delta":{"content":"B"}}]}\r\n\r\n'
    chunks = [frame_a[:-4], b"\r", b"\n\r\n", frame_b]
    result2 = await consume_sse(_SseResponse(chunks), time.perf_counter())
    assert result2.content == "AB"
    assert result2.total_frames == 2
    assert result2.malformed_frames == 0


async def test_a24_sse_multiple_data_lines_in_one_event() -> None:
    payload = (
        b'data: {"choices":[{"delta":{"content":"A"}}]}\n'
        b'data: {"choices":[{"delta":{"content":"B"}}]}\n\n'
    )
    result = await consume_sse(_SseResponse([payload]), time.perf_counter())
    assert result.content == "AB"
    assert result.total_frames == 2
    assert result.malformed_frames == 0


async def test_a24_truncated_and_malformed_json_frames_do_not_pollute_content() -> None:
    truncated = b'data: {"choices":[{"delta":{"content":"hel'
    result = await consume_sse(_SseResponse([truncated]), time.perf_counter())
    assert result.content == ""
    assert result.malformed_frames == 1

    stream = (
        b'data: {"choices":[{"delta":{"content":"OK"}}]}\n\n'
        b'data: {"choices":[{"delta":{"content":"MORE'
    )
    partial = await consume_sse(_SseResponse([stream]), time.perf_counter())
    assert partial.content == "OK"
    assert partial.malformed_frames == 1
    assert "MORE" not in partial.content

    malformed = b'data: {"broken": }\n\n'
    bad = await consume_sse(_SseResponse([malformed]), time.perf_counter())
    assert bad.content == ""
    assert bad.malformed_frames == 1


async def test_a28_oversized_json_like_line_is_dropped_and_next_line_decodes() -> None:
    oversized = b"data: " + b'{"pad":"' + b"x" * (MAX_SSE_LINE_BYTES + 4096)
    following = (
        b'data: {"choices":[{"delta":{"content":"OK"}}]}\n\n'
    )
    result = await consume_sse(
        _SseResponse([oversized + b'\n', following]), time.perf_counter()
    )
    assert result.line_truncated is True
    assert result.malformed_frames >= 1
    assert result.content == "OK"
    assert '{"pad"' not in result.content


async def test_a24_chat_raises_retryable_error_for_malformed_sse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _noop(url: str, *, field: str = "URL") -> None:
        return None

    monkeypatch.setattr("agent_eval.services.adapter.target_api.assert_url_allowed", _noop)
    sse_payload = (
        b'data: {"choices":[{"delta":{"content":"OK"}}]}\n\n'
        b'data: {"choices":[{"delta":{"content":"MORE'
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=sse_payload,
        )

    env = EnvContext(
        id=1,
        base_url="http://127.0.0.1:8002",
        health_path="/health",
        api_method="POST",
        api_path="/chat",
        headers_template=None,
        body_template={"query": "{{query}}"},
        is_stream=True,
        extractors=None,
        pre_hook=None,
        timeout_seconds=5.0,
        verify_ssl=False,
    )
    adapter = TargetApiAdapter(env)
    adapter._shared_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(TargetApiError) as captured:
            await adapter.chat("hello")
        assert captured.value.retryable is True
    finally:
        await adapter.aclose()


# --------------------------------------------------------------------------- #
# R2-A25：超大报文优先消费 pre_aggregated 流式聚合结果
# --------------------------------------------------------------------------- #
AGGREGATE_SPEC = {
    "rules": [
        {
            "id": "stream-answer",
            "path": "$._frames[*].data",
            "aggregate": {
                "modes": [
                    {
                        "when": {"path": "$.event", "in": ["answer"]},
                        "op": "append",
                        "value": ["$.content"],
                    }
                ],
                "separator": "",
            },
        }
    ],
    "fallback_content": False,
}


async def test_a25_large_sse_pre_aggregated_result_is_returned() -> None:
    frame_payload = json.dumps(
        {"data": {"event": "answer", "content": "x" * 12000}},
        separators=(",", ":"),
    ).encode()
    chunk = b"data: " + frame_payload + b"\n\n"
    response = _SseResponse([chunk] * 260)
    sse_result = await consume_sse(
        response, time.perf_counter(), extractors={"final_answer": AGGREGATE_SPEC}
    )
    assert ("final_answer", 0) in sse_result.pre_aggregated
    context = ExtractionContext(
        payload=sse_result.merged_metadata,
        frames=sse_result.frames,
        content=sse_result.content,
        pre_aggregated=sse_result.pre_aggregated,
        total_frames=sse_result.total_frames,
    )
    assert extractor_module.document_weight(context) > extractor_module.EXTRACT_MAX_DOCUMENT_BYTES
    final_answer, _fields, trace = await extractor_module.extract_response(
        context, {"final_answer": AGGREGATE_SPEC}
    )
    assert final_answer == "x" * 2_000_000
    assert trace["final_answer"]["take"] == "aggregate"


async def test_a25_large_jsonpath_and_template_rules_still_rejected() -> None:
    huge = ExtractionContext(
        payload={"data": {"answer": "hidden"}, "pad": "p" * (extractor_module.EXTRACT_MAX_DOCUMENT_BYTES + 1024)},
        content="text",
    )
    final_answer, _fields, trace = await extractor_module.extract_response(
        huge, {"final_answer": {"rules": [{"path": "$..answer"}]}}
    )
    assert final_answer is None
    assert trace["final_answer"]["error"] == extractor_module.LARGE_EXTRACT_ERROR

    tpl_answer, _fields2, tpl_trace = await extractor_module.extract_response(
        huge, {"final_answer": {"template": "{{ _content }}"}}
    )
    assert tpl_answer is None
    assert tpl_trace["final_answer"]["error"] == extractor_module.LARGE_EXTRACT_ERROR


# --------------------------------------------------------------------------- #
# R2-A26：Jinja2 AST 深度/节点数、+ 拼接预算与异常安全
# --------------------------------------------------------------------------- #
def test_a26_concat_budget_rejects_chained_sequence_and_string() -> None:
    seq_template = "{{ " + " + ".join(["[0]*20000"] * 20) + " }}"
    errors: list[str] = []
    started = time.perf_counter()
    render_text(seq_template, {}, errors)
    assert errors and "拼接" in errors[0]
    assert time.perf_counter() - started < 2.0

    # 单次乘法 20000 未超上限，但拼接链超过输出上限 2MB 需拦截
    long_template = "{{ " + " + ".join(['"x" * 10000'] * 220) + " }}"
    errors2: list[str] = []
    render_text(long_template, {}, errors2)
    assert errors2


def test_a26_ast_depth_and_node_limits_are_enforced() -> None:
    chain_150 = "{{ " + " + ".join(["[0]*20000"] * 150) + " }}"
    with pytest.raises(ValueError):
        validate_jinja_template(chain_150)

    deep = "{{ " + "(" * 100 + "1" + ")" * 100 + " }}"
    with pytest.raises(ValueError):
        validate_jinja_template(deep)

    wide = "{{ [" + ",".join(["1"] * 2200) + "] }}"
    with pytest.raises(ValueError):
        validate_jinja_template(wide)

    errors: list[str] = []
    render_text(deep, {"x": 1}, errors)
    assert errors


def test_a26_extraction_template_errors_are_safe_and_normal_plus_works() -> None:
    errors: list[str] = []
    result = render_extraction_template(
        "{{ " + " + ".join(["[0]*20000"] * 20) + " }}", {}, errors=errors
    )
    assert result is None
    assert errors

    assert render_text('{{ "a" + "b" }}', {})[0] == "ab"
    assert render_text("{{ 1 + 2 }}", {})[0] == "3"
    assert render_text("{{ x + y }}", {"x": "账", "y": "单"})[0] == "账单"


# --------------------------------------------------------------------------- #
# R2-A27：运行期 partial.required_facts 任一未命中即 fail-closed
# --------------------------------------------------------------------------- #
def _partial_runtime_snapshot(required_facts: list[str]) -> dict[str, Any]:
    return {
        "grading_mode": "ANSWER_CONTRACT",
        "input_type": "UNDERSPECIFIED",
        "as_of": "2026-10",
        "answer_envelope": {
            "must": [
                {
                    "id": "bill_total",
                    "kind": "scalar",
                    "label": "账单总额",
                    "value": 268.5,
                    "unit": "CNY",
                }
            ],
            "extras_policy": "lenient",
        },
        "response_contract": {
            "allowed": ["clarify", "partial"],
            "clarify": {"must_ask_slot": ["time_range"]},
            "partial": {
                "must_disclose": True,
                "required_facts": required_facts,
            },
        },
    }


async def test_a27_partial_required_facts_mixed_invalid_fails_closed() -> None:
    answer = "仅查到本期账单总额 268.5 元，明细暂时无法获取。"
    mixed = await grade_answer(
        snapshot=_partial_runtime_snapshot(["账单总额", "不存在的名称"]),
        turn_records=[{"query": "账单多少？", "final_answer": answer}],
    )
    assert mixed.passed is False
    assert mixed.gates["facts"] is False
    assert any("partial_required_facts_unmatched" in note for note in mixed.notes)
    assert any(
        fact.fact_id == "partial_required_facts_unmatched" for fact in mixed.facts
    )

    valid = await grade_answer(
        snapshot=_partial_runtime_snapshot(["账单总额"]),
        turn_records=[{"query": "账单多少？", "final_answer": answer}],
    )
    assert valid.passed is True, valid.to_dict()

    all_bad = await grade_answer(
        snapshot=_partial_runtime_snapshot(["不存在A", "不存在B"]),
        turn_records=[{"query": "账单多少？", "final_answer": answer}],
    )
    assert all_bad.passed is False
    assert all_bad.gates["facts"] is False


def test_a27_partial_required_facts_unmatched_direct() -> None:
    from agent_eval.services.grading.types import BehaviorResult

    envelope = SimpleNamespace(
        must=[FactAtom(id="bill_total", kind="scalar", label="账单总额", value=268.5)]
    )
    contract = SimpleNamespace(
        partial=SimpleNamespace(required_facts=["账单总额", "bad"])
    )
    behavior = BehaviorResult(detected="partial", allowed=True)
    assert partial_required_facts_unmatched(contract, envelope, behavior) is True  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# R2-A29：reset_execution_trace 无 trace_ref 兜底纳入 journal 并修正计数
# --------------------------------------------------------------------------- #
def _trace_files(execution_id: int) -> tuple[Any, Any, Any]:
    base = trace_store.root / "p_4301" / "2026-01" / "t_adhoc"
    base.mkdir(parents=True, exist_ok=True)
    return (
        base / f"exec_{execution_id}.json.zst",
        base / f"exec_{execution_id}.journal.json.zst",
        base / f"exec_{execution_id}.secrets.enc",
    )


async def test_a29_reset_trace_fallback_counts_journal_and_secrets() -> None:
    main, journal, secrets = _trace_files(123)
    journal.write_bytes(b"journal")
    removed_only_journal = await trace_store.reset_execution_trace(
        project_id=4301, execution_id=123, trace_ref=None
    )
    assert removed_only_journal == 1
    assert not journal.exists()

    main2, journal2, secrets2 = _trace_files(124)
    secrets2.write_bytes(b"secret")
    removed_only_secrets = await trace_store.reset_execution_trace(
        project_id=4301, execution_id=124, trace_ref=None
    )
    assert removed_only_secrets == 1
    assert not secrets2.exists()

    main3, journal3, secrets3 = _trace_files(125)
    for path in (main3, journal3, secrets3):
        path.write_bytes(b"data")
    removed_all = await trace_store.reset_execution_trace(
        project_id=4301, execution_id=125, trace_ref=None
    )
    assert removed_all == 3
    assert not any(path.exists() for path in (main3, journal3, secrets3))

    main4, journal4, secrets4 = _trace_files(126)
    for path in (main4, journal4, secrets4):
        path.write_bytes(b"data")
    ref = "p_4301/2026-01/t_adhoc/exec_126.json.zst"
    removed_ref = await trace_store.reset_execution_trace(
        project_id=4301, execution_id=126, trace_ref=ref
    )
    assert removed_ref == 3
    assert not any(path.exists() for path in (main4, journal4, secrets4))


# --------------------------------------------------------------------------- #
# R2-A30：阶段 B 写盘失败保留 secrets + refresh_guard 存在性保护
# --------------------------------------------------------------------------- #
class _FakeSchedulerDB:
    def __init__(self, record: SimpleNamespace) -> None:
        self.record = record
        self.committed = False

    async def scalar(self, _stmt: Any) -> Any:
        return self.record

    async def get(self, _model: Any, _pk: int) -> Any:
        return None

    async def commit(self) -> None:
        self.committed = True


def _fake_scoped_session(db: _FakeSchedulerDB):
    @asynccontextmanager
    async def _cm(*_args: Any, **_kwargs: Any):
        yield db

    return _cm


async def test_a30_stage_b_save_failure_preserves_secrets_after_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_eval.services.notifications import emitter as notifications_emitter

    record = SimpleNamespace(
        id=930001,
        task_id=None,
        reclaim_count=0,
        status="COMPLETED",
        telemetry_status="PARTIAL",
        telemetry_attempts=4,
        telemetry_next_retry_at=None,
    )
    db = _FakeSchedulerDB(record)

    async def _fail_save(*_args: Any, **_kwargs: Any) -> Any:
        raise TraceStorageError("disk full")

    deleted: list[Any] = []

    async def _delete_secrets(**_kwargs: Any) -> None:
        deleted.append(_kwargs)

    async def _emit(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(telemetry_scheduler, "open_scoped_session", _fake_scoped_session(db))
    monkeypatch.setattr(trace_store, "save_execution_trace", _fail_save)
    monkeypatch.setattr(trace_store, "delete_execution_secrets", _delete_secrets)
    monkeypatch.setattr(notifications_emitter, "emit_notification_event", _emit)

    ref = await trace_store.write_turn_payload(
        project_id=1,
        execution_id=930001,
        task_id=None,
        turn_index=1,
        payload={"turns": {"1": {"final_answer": "ok"}}},
    )
    await trace_store.write_execution_secrets(
        project_id=1, ref=ref.ref, values={"RUNTIME-A30-SECRET"}
    )
    secrets_path = trace_store._secrets_path(ref.ref, 1)
    assert secrets_path.exists()
    try:
        committed = await telemetry_scheduler._commit_result(
            execution_id=930001,
            project_id=1,
            stage=None,
            domain_id=None,
            expected_reclaim_count=0,
            expected_status="PARTIAL",
            expected_attempts=4,
            result=TelemetryCollectResult.complete([]),
            provider_id=None,
            trace_ref=ref.ref,
            had_runtime_secrets=True,
        )
        assert committed is True
        assert db.committed is True
        assert record.telemetry_status == "FAILED"
        assert deleted == []
        assert secrets_path.exists()
        assert (
            await telemetry_refresh_block_reason(project_id=1, trace_ref=ref.ref)
            == RUNTIME_SECRETS_PRESENT_REASON
        )
    finally:
        await trace_store.delete_execution_trace(project_id=1, ref=ref.ref)


async def test_a30_stage_b_success_persists_flag_then_deletes_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = SimpleNamespace(
        id=930002,
        task_id=None,
        reclaim_count=0,
        status="COMPLETED",
        telemetry_status="PARTIAL",
        telemetry_attempts=0,
        telemetry_next_retry_at=None,
    )
    db = _FakeSchedulerDB(record)
    saved_payloads: list[dict[str, Any]] = []
    deleted: list[Any] = []

    async def _save(**kwargs: Any) -> Any:
        saved_payloads.append(kwargs["payload"])
        return SimpleNamespace()

    async def _delete_secrets(**kwargs: Any) -> None:
        deleted.append(kwargs)

    monkeypatch.setattr(telemetry_scheduler, "open_scoped_session", _fake_scoped_session(db))
    monkeypatch.setattr(trace_store, "save_execution_trace", _save)
    monkeypatch.setattr(trace_store, "delete_execution_secrets", _delete_secrets)

    committed = await telemetry_scheduler._commit_result(
        execution_id=930002,
        project_id=1,
        stage=None,
        domain_id=None,
        expected_reclaim_count=0,
        expected_status="PARTIAL",
        expected_attempts=0,
        result=TelemetryCollectResult.complete([]),
        provider_id=None,
        trace_ref="p_1/2026-01/t_adhoc/exec_930002.json.zst",
        had_runtime_secrets=True,
    )
    assert committed is True
    assert saved_payloads and saved_payloads[0]["telemetry"]["runtime_secrets_discarded"] is True
    assert len(deleted) == 1


async def test_a30_refresh_guard_blocks_when_secrets_file_exists() -> None:
    ref = await trace_store.write_turn_payload(
        project_id=4310,
        execution_id=31,
        task_id=None,
        turn_index=1,
        payload={"turns": {"1": {"final_answer": "ok"}}},
    )
    await trace_store.write_execution_secrets(
        project_id=4310, ref=ref.ref, values={"RUNTIME-GUARD-SECRET"}
    )
    try:
        reason = await telemetry_refresh_block_reason(
            project_id=4310, trace_ref=ref.ref
        )
        assert reason == RUNTIME_SECRETS_PRESENT_REASON
        await trace_store.delete_execution_secrets(project_id=4310, ref=ref.ref)
        assert await telemetry_refresh_block_reason(project_id=4310, trace_ref=ref.ref) is None
    finally:
        await trace_store.delete_execution_trace(project_id=4310, ref=ref.ref)


# --------------------------------------------------------------------------- #
# R2-D10：task_delete 预览口径与所选类别严格一致
# --------------------------------------------------------------------------- #
class _FakeCountResult:
    def __init__(self, value: int) -> None:
        self.value = value

    def scalar_one(self) -> int:
        return self.value


class _FakeCleanupDB:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def execute(self, stmt: Any, params: dict[str, Any]) -> _FakeCountResult:
        self.calls.append((str(stmt), dict(params)))
        return _FakeCountResult(5)


def _fake_cleanup_session(db: _FakeCleanupDB):
    @asynccontextmanager
    async def _cm(*_args: Any, **_kwargs: Any):
        yield db

    return _cm


async def test_d10_task_preview_matches_selected_categories(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_eval.services.maintenance import cleanup as cleanup_module

    policy = RetentionPolicy(
        trace_retention_days=30,
        execution_retention_days=30,
        task_retention_days=30,
        batch_size=100,
        max_batches_per_cycle=1,
        sleep_ms=0,
    )
    project = SimpleNamespace(id=1, domain_id=None, stage=None)
    service = CleanupService(policy)

    db_task_only = _FakeCleanupDB()
    monkeypatch.setattr(
        cleanup_module, "open_scoped_session", _fake_cleanup_session(db_task_only)
    )
    stats = await service._preview_project(project, {CATEGORY_TASK}, policy)
    assert stats[CATEGORY_TASK] == 5
    stmt_text, params = db_task_only.calls[0]
    assert "e.finished_at" not in stmt_text
    assert "execution_cutoff" not in params

    db_combined = _FakeCleanupDB()
    monkeypatch.setattr(
        cleanup_module, "open_scoped_session", _fake_cleanup_session(db_combined)
    )
    stats2 = await service._preview_project(
        project, {CATEGORY_EXECUTION, CATEGORY_TASK}, policy
    )
    assert stats2[CATEGORY_TASK] == 5 and stats2[CATEGORY_EXECUTION] == 5
    task_calls = [call for call in db_combined.calls if "batch_task" in call[0]]
    assert task_calls and "e.finished_at" in task_calls[0][0]
    assert "execution_cutoff" in task_calls[0][1]
