"""Self-Review WP02 regressions (SR-08 ~ SR-12 / SR-17 / SR-19)."""

from __future__ import annotations

import time
from decimal import Decimal
from typing import Any

import pytest

from agent_eval.schemas.case import FactAtom
from agent_eval.services.adapter import extractor as extractor_module
from agent_eval.services.adapter.extractor import ExtractionContext
from agent_eval.services.adapter.sse import consume_sse
from agent_eval.services.case_workbench.fields import strict_value_equal
from agent_eval.services.grading.matchers import match_banned, match_fact
from agent_eval.services.grading.normalize import (
    contains_any_unnegated,
    iter_unnegated_numbers,
)
from agent_eval.services.io import streaming_excel
from agent_eval.services.telemetry import refresh_guard
from agent_eval.services.telemetry.refresh_guard import (
    RUNTIME_SECRETS_PRESENT_REASON,
    telemetry_refresh_block_reason,
)
from agent_eval.services.templating import engine as templating_engine


class _SseResponse:
    encoding = "utf-8"

    def __init__(self, chunks: list[bytes]):
        self._chunks = chunks

    async def aiter_bytes(self):
        for chunk in self._chunks:
            yield chunk


def test_sr08_negation_guard_stops_at_clause_and_newline_boundaries() -> None:
    assert contains_any_unnegated("备注：无。\n内部密码123", ["内部密码"]) == "内部密码"
    assert contains_any_unnegated("优惠：无，10元", ["10"]) == "10"
    assert contains_any_unnegated("是否优惠：无。含税", ["含税"]) == "含税"
    assert contains_any_unnegated("不，含税", ["含税"]) == "含税"

    for text in ("不含税", "不包含税", "不 含税", "不再包含税"):
        assert contains_any_unnegated(text, ["含税"]) is None, text
    assert contains_any_unnegated("不含10", ["10"]) is None
    assert iter_unnegated_numbers("不含10") == []
    assert iter_unnegated_numbers("优惠：无，10元") == [Decimal(10)]
    assert iter_unnegated_numbers("−10") == [Decimal(-10)]
    assert contains_any_unnegated("共 1,000 元", ["1,000"]) == "1,000"
    assert contains_any_unnegated("共 11,000 元", ["1,000"]) is None
    assert contains_any_unnegated("共 １０ 元", ["10"]) == "10"


def test_sr08_set_and_must_not_respect_negated_numbers() -> None:
    banned = FactAtom(id="banned.10", kind="set", values=["10"], aliases=[], value_aliases=[])
    assert match_banned(banned, "不含10") is None
    assert match_banned(banned, "优惠：无，10元") == "10"

    positive = FactAtom(id="set.10", kind="set", values=["10"], aliases=[], value_aliases=[])
    assert match_fact(positive, "不含10", []).passed is False
    assert match_fact(positive, "优惠：无，10元", []).passed is True


async def test_sr09_refresh_guard_allows_pending_and_partial(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _estimate(**_: Any) -> int:
        return 10

    async def _read(**_: Any) -> dict[str, Any]:
        return {"telemetry": {}}

    async def _exists(**_: Any) -> bool:
        return True

    monkeypatch.setattr(refresh_guard.trace_store, "estimate_decompressed_size", _estimate)
    monkeypatch.setattr(refresh_guard.trace_store, "read_execution_trace", _read)
    monkeypatch.setattr(refresh_guard.trace_store, "execution_secrets_exist", _exists)

    assert (
        await telemetry_refresh_block_reason(
            project_id=1, trace_ref="ref", telemetry_status="PENDING"
        )
        is None
    )
    assert (
        await telemetry_refresh_block_reason(
            project_id=1, trace_ref="ref", telemetry_status="PARTIAL"
        )
        is None
    )
    assert (
        await telemetry_refresh_block_reason(
            project_id=1, trace_ref="ref", telemetry_status="ENRICHED"
        )
        == RUNTIME_SECRETS_PRESENT_REASON
    )
    assert (
        await telemetry_refresh_block_reason(
            project_id=1, trace_ref="ref", telemetry_status="FAILED"
        )
        == RUNTIME_SECRETS_PRESENT_REASON
    )


async def test_sr10_plain_text_bracket_frames_are_not_malformed() -> None:
    body = (
        b"data: [1] \xe5\xbc\x95\xe7\x94\xa8\xe6\x9d\xa5\xe6\xba\x90\n\n"
        b"data: [\xe5\x8f\x82\xe8\x80\x83\xe6\x96\x87\xe6\xa1\xa3](https://example.test)\n\n"
        b"data: [\xe6\xb3\xa8\xe6\x84\x8f] ok\n\n"
        b"data: {example}\n\n"
    )
    result = await consume_sse(_SseResponse([body]), time.perf_counter())
    assert result.malformed_frames == 0
    assert "[1]" in result.content
    assert "[注意]" in result.content
    assert "{example}" in result.content

    multi = b"data: [1] a\ndata: [2] b\n\n"
    multi_result = await consume_sse(_SseResponse([multi]), time.perf_counter())
    assert multi_result.malformed_frames == 0
    assert len(multi_result.raw_lines) == 1

    truncated = b'data: {"choices":[{"delta":{"content":"hel'
    bad = await consume_sse(_SseResponse([truncated]), time.perf_counter())
    assert bad.malformed_frames == 1


async def test_sr11_large_response_respects_disabled_fallbacks() -> None:
    spec = {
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
        "legacy_fallback": False,
        "fallback_content": False,
    }
    context = ExtractionContext(
        payload={
            "data": {"answer": "hidden"},
            "pad": "p" * (extractor_module.EXTRACT_MAX_DOCUMENT_BYTES + 64),
        },
        content="text",
        streaming=True,
    )
    answer, _fields, _trace = await extractor_module.extract_response(
        context, {"final_answer": spec}
    )
    assert answer is None


def test_sr12_issue_candidates_spill_to_sqlite_and_keep_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(streaming_excel, "_ISSUE_SPILL_THRESHOLD", 2)
    accumulator = streaming_excel._TaskStreamAccumulator(borderline_score=70.0)
    rows = [
        {"status_code": "FAIL", "priority": "P2", "case_code": "C", "total_score": 10},
        {"status_code": "ERROR", "priority": "P0", "case_code": "A", "total_score": 0},
        {"status_code": "FAIL", "priority": "P0", "case_code": "B", "total_score": 20},
        {
            "status_code": "PASS",
            "priority": "P0",
            "case_code": "D",
            "total_score": 99,
            "lucky_pass": "否",
        },
    ]
    for row in rows:
        accumulator.add(row)
    assert accumulator.issue_total == 3
    assert accumulator._issue_spill is not None
    spill_dir = accumulator._issue_spill._dir
    codes = [row[2] for row in accumulator.iter_issue_rows()]
    assert codes == ["A", "B", "C"]
    accumulator.close()
    assert not __import__("os").path.exists(spill_dir)


def test_sr17_strict_value_equal_rejects_bool_int_confusion() -> None:
    assert strict_value_equal(1, True) is False
    assert strict_value_equal(0, False) is False
    assert strict_value_equal({"a": 0}, {"a": False}) is False
    assert strict_value_equal({"a": [1, 2]}, {"a": [1, 2]}) is True
    assert strict_value_equal(True, True) is True


def test_sr19_compile_expression_maps_parse_recursion_to_budget_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom(_text: str) -> Any:
        raise RecursionError("deep")

    monkeypatch.setattr(templating_engine._ENV, "parse", _boom)
    with pytest.raises(templating_engine._TemplateBudgetError):
        templating_engine._compile_expression.cache_clear()
        templating_engine._compile_expression("x")
    templating_engine._compile_expression.cache_clear()
