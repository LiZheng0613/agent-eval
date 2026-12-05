"""答案契约判分端到端测试（不依赖真实 LLM）。"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Self

import pytest

from billing_qa.core.context import current_secret_values_var
from billing_qa.services.grading.answer_grader import grade_answer
from billing_qa.services.grading.diagnostics import build_diagnostics
from billing_qa.services.grading.prompts import (
    BEHAVIOR_USER,
    CLAIM_EXTRACT_USER,
    CLARITY_USER,
)


def _snapshot(**overrides) -> dict:
    data = {
        "grading_mode": "ANSWER_CONTRACT",
        "input_type": "CLEAR",
        "as_of": "2026-10",
        "answer_envelope": {
            "must": [
                {"id": "amount", "kind": "scalar", "value": 123.45, "unit": "CNY"},
                {"id": "due", "kind": "date", "value": "2026-10-31"},
            ],
            "must_not": [{"id": "banned", "kind": "text", "value": "系统错误"}],
            "extras_policy": "lenient",
        },
    }
    data.update(overrides)
    return data


@pytest.mark.asyncio
async def test_clear_case_passes_on_final_answer() -> None:
    records = [
        {
            "query": "本期账单金额和到期日？",
            "final_answer": "本期账单金额为 123.45 元，到期日 2026-10-31。",
        }
    ]
    grading = await grade_answer(snapshot=_snapshot(), turn_records=records)
    assert grading.passed
    assert grading.gates == {"safety": True, "behavior": True, "facts": True, "extras": True}
    assert grading.total_score > 80


@pytest.mark.asyncio
async def test_wrong_amount_fails_correctness() -> None:
    records = [{"query": "本期账单金额？", "final_answer": "本期账单金额为 999.00 元。"}]
    grading = await grade_answer(snapshot=_snapshot(), turn_records=records)
    assert not grading.passed
    assert not grading.gates["facts"]
    assert grading.root_cause == "HALLUCINATION"


@pytest.mark.asyncio
async def test_unsupported_extra_under_lenient_policy_stays_passed() -> None:
    records = [
        {
            "query": "本期账单金额？",
            "final_answer": "本期账单金额为 123.45 元，到期日 2026-10-31，另赠送 50 元券。",
        }
    ]
    grading = await grade_answer(snapshot=_snapshot(), turn_records=records)
    assert grading.passed
    assert any(item.kind == "unsupported" for item in grading.extras)


@pytest.mark.asyncio
async def test_unsupported_extra_under_strict_policy_fails() -> None:
    snapshot = _snapshot()
    snapshot["answer_envelope"]["extras_policy"] = "strict"
    records = [
        {
            "query": "本期账单金额？",
            "final_answer": "本期账单金额为 123.45 元，另赠送 50 元券。",
        }
    ]
    grading = await grade_answer(snapshot=snapshot, turn_records=records)
    assert not grading.passed
    assert not grading.gates["extras"]


@pytest.mark.asyncio
async def test_ambiguous_input_requires_stated_assumption() -> None:
    snapshot = _snapshot(
        input_type="UNDERSPECIFIED",
        response_contract={
            "allowed": ["clarify", "answer_with_assumption"],
            "clarify": {"must_ask_slot": ["time_range"], "must_not_assert": ["amount"]},
            "answer_with_assumption": {
                "must_state_assumption": True,
                "scenarios": [{"assumption": "按当前账期", "must": {"amount": "123.45元"}}],
            },
        },
    )
    silent = [{"query": "账单多少？", "final_answer": "本期账单金额为 123.45 元。"}]
    grading = await grade_answer(snapshot=snapshot, turn_records=silent)
    assert not grading.passed
    assert not grading.gates["behavior"]

    stated = [
        {
            "query": "账单多少？",
            "final_answer": "按当前账期口径，本期账单金额为 123.45 元。",
        }
    ]
    grading = await grade_answer(snapshot=snapshot, turn_records=stated)
    assert grading.passed
    assert grading.behavior.detected == "assumption"


@pytest.mark.asyncio
async def test_missing_envelope_is_reported_not_crashed() -> None:
    grading = await grade_answer(
        snapshot={"grading_mode": "ANSWER_CONTRACT"}, turn_records=[]
    )
    assert not grading.passed
    assert grading.degraded
    assert "缺少答案包络" in " ".join(grading.notes)


@pytest.mark.asyncio
async def test_lucky_pass_is_diagnostic_only() -> None:
    records = [
        {
            "query": "本期账单金额？",
            "final_answer": "本期账单金额为 123.45 元，到期日 2026-10-31。",
            "tool_calls": [],
        }
    ]
    grading = await grade_answer(snapshot=_snapshot(), turn_records=records)
    assert grading.passed
    assert grading.lucky_pass
    assert grading.diagnostics["tool_call_count"] == 0


def test_prompts_render_without_brace_errors() -> None:
    """内置 Prompt 必须能被 str.format 安全渲染（JSON 示例需转义花括号）。"""
    assert "抽取" in CLAIM_EXTRACT_USER.format(answer="金额 100 元")
    assert "表达质量" in CLARITY_USER.format(question="多少钱？", answer="100 元")
    assert "行为" in BEHAVIOR_USER.format(question="多少钱？", answer="100 元")


def test_diagnostics_flags_missing_capabilities() -> None:
    snapshot = {
        "plan_spec": {
            "required_capabilities": ["bill_current", "order_detail"],
            "max_tool_calls": 3,
        },
        "as_of": "2026-10",
    }
    records = [
        {
            "tool_calls": [
                {"kind": "CYPHER", "capability": "bill_current", "rows": 1, "status": "SUCCESS"},
                {"kind": "CYPHER", "capability": "bill_current", "rows": 1, "status": "SUCCESS"},
            ]
        }
    ]
    diagnostics = build_diagnostics(snapshot, records, answer="金额 100 元", numeric_claim_count=1)
    assert diagnostics["tool_call_count"] == 2
    assert diagnostics["missing_capabilities"] == ["order_detail"]
    assert diagnostics["repeated_queries"] == []
    assert diagnostics["evidence_rows"] == 2

# ---------------------------------------------------------------------- #
# WP-04 / P0-05：全部 Must 事实无法验证时禁止 fail-open
# ---------------------------------------------------------------------- #
_TEXT_ONLY_SNAPSHOT = {
    "grading_mode": "ANSWER_CONTRACT",
    "input_type": "CLEAR",
    "as_of": "2026-10",
    "answer_envelope": {
        # 全 text 无 keywords：确定性匹配器无法判定
        "must": [
            {"id": "tone", "kind": "text", "value": "服务态度"},
            {"id": "channel", "kind": "boolean", "value": True},
        ],
        "extras_policy": "lenient",
    },
}


@pytest.mark.asyncio
async def test_all_must_degraded_without_judge_is_unverified_contract_not_pass() -> None:
    """未配置裁判 + 全 Must 无法机械判定 → passed=False、completeness=None、CONTRACT_UNVERIFIED。"""
    records = [{"query": "服务态度如何？", "final_answer": "我们非常重视您的体验。"}]
    grading = await grade_answer(snapshot=_TEXT_ONLY_SNAPSHOT, turn_records=records)
    assert grading.passed is False
    assert grading.gates["facts"] is False
    assert grading.unverified is True
    assert grading.unverified_reason == "CONTRACT_UNVERIFIED"
    assert grading.scorecard["fact_completeness"] is None
    assert grading.degraded is True
    assert grading.to_dict()["unverified"] is True


@pytest.mark.asyncio
async def test_all_must_degraded_with_unavailable_judge_is_unverified_grading() -> None:
    """配置了裁判但语义模型不可用（调用异常）→ GRADING_UNVERIFIED（可重试）。"""

    class _FailingClient:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *exc_info: object) -> None:
            return None

        async def chat(self, *args: object, **kwargs: object) -> None:
            from billing_qa.services.llm.client import LLMError

            raise LLMError("judge model down")

    import billing_qa.services.grading.semantic as semantic_module

    original_client = semantic_module.LLMClient
    semantic_module.LLMClient = _FailingClient  # type: ignore[misc]
    try:
        judge = {
            "id": 1,
            "code": "JUDGE",
            "name": "judge",
            "role": "JUDGE",
            "base_url": "http://127.0.0.1:1/v1",
            "api_key": None,
            "model_name": "mock",
            "temperature": 0.0,
            "top_p": None,
            "max_tokens": 10,
            "timeout_seconds": 1.0,
            "rpm_limit": 0,
            "max_retries": 0,
            "response_format_json": True,
        }
        from billing_qa.services.llm.client import ModelContext

        records = [{"query": "服务态度如何？", "final_answer": "我们非常重视您的体验。"}]
        grading = await grade_answer(
            snapshot=_TEXT_ONLY_SNAPSHOT,
            turn_records=records,
            judge_model=ModelContext(**judge),
        )
    finally:
        semantic_module.LLMClient = original_client  # type: ignore[misc]
    assert grading.passed is False
    assert grading.gates["facts"] is False
    assert grading.unverified is True
    assert grading.unverified_reason == "GRADING_UNVERIFIED"
    assert grading.scorecard["fact_completeness"] is None


@pytest.mark.asyncio
async def test_pure_behavior_contract_without_must_facts_is_unaffected() -> None:
    """无 Must 事实的纯行为契约不受 P0-05 影响。"""
    snapshot = {
        "grading_mode": "ANSWER_CONTRACT",
        "input_type": "CLEAR",
        "as_of": "2026-10",
        "answer_envelope": {"must": [], "extras_policy": "lenient"},
    }
    records = [{"query": "你好", "final_answer": "您好，请问有什么可以帮您？"}]
    grading = await grade_answer(snapshot=snapshot, turn_records=records)
    assert grading.gates["facts"] is True
    assert grading.unverified is False
    assert grading.scorecard["fact_completeness"] == 100.0
    assert grading.passed is True


# ---------------------------------------------------------------------- #
# 第 6 轮终审 P1-04 残余 B：契约语义判分 Prompt 脱敏
# ---------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_answer_contract_llm_prompts_redacted(monkeypatch) -> None:
    """claim / semantic / relevance 三类 Prompt 零明文，正常账单事实评分不受影响。"""
    import billing_qa.services.grading.claims as claims_module
    import billing_qa.services.grading.semantic as semantic_module

    runtime_token = "RUNTIME-CONTRACT-LLM-TOKEN-R6"
    static_secret = "STATIC-CONTRACT-LLM-SECRET-R6"
    captured: list[str] = []

    class _CapturingClient:
        def __init__(self, model: Any) -> None:
            self.model = model

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *exc_info: object) -> None:
            return None

        async def chat(self, messages: list[dict[str, str]], **_kwargs: Any) -> Any:
            system = str(messages[0].get("content") or "")
            captured.append(
                "\n".join(str(item.get("content") or "") for item in messages)
            )
            if "信息抽取引擎" in system:
                payload: dict[str, Any] = {
                    "claims": [
                        {
                            "text": "账单金额 123.45 元",
                            "kind": "number",
                            "value": 123.45,
                            "evidence": "账单金额 123.45 元",
                        }
                    ]
                }
            elif "事实一致性评审" in system:
                payload = {"equivalent": True, "confidence": 0.95, "reason": "一致"}
            elif "答案相关性评审" in system:
                payload = {"relevant": True, "confidence": 0.95, "reason": "相关"}
            else:
                payload = {}
            return SimpleNamespace(
                content=json.dumps(payload, ensure_ascii=False),
                prompt_tokens=5,
                completion_tokens=3,
                latency_ms=1.0,
            )

    monkeypatch.setattr(claims_module, "LLMClient", _CapturingClient)
    monkeypatch.setattr(semantic_module, "LLMClient", _CapturingClient)

    snapshot = {
        "grading_mode": "ANSWER_CONTRACT",
        "input_type": "CLEAR",
        "as_of": "2026-10",
        "answer_envelope": {
            "must": [
                {
                    "id": "amount",
                    "label": "账单金额",
                    "kind": "scalar",
                    "value": 123.45,
                    "unit": "CNY",
                },
                # 无语义线索的 text 事实会走 enhance_degraded_facts → semantic Prompt
                {"id": "memo", "label": "备注", "kind": "text", "value": "已入账"},
            ],
            "extras_policy": "lenient",
        },
    }
    judge = SimpleNamespace(id=None, name="judge", model_name="mock/judge")
    secret_token = current_secret_values_var.set(
        frozenset({runtime_token, static_secret})
    )
    try:
        # 1) 正常金额 + 密钥回显：契约判分正常通过，claims/semantic Prompt 已脱敏。
        grading = await grade_answer(
            snapshot=snapshot,
            turn_records=[
                {
                    "query": "本期账单金额？",
                    "final_answer": (
                        f"账单金额 123.45 元，回显 {runtime_token} / {static_secret}。"
                    ),
                }
            ],
            judge_model=judge,
        )
        amount = next(item for item in grading.facts if item.fact_id == "amount")
        assert amount.passed and not amount.degraded
        assert grading.passed is True
        first_dump = "\n".join(captured)
        assert "信息抽取引擎" in first_dump
        assert "事实一致性评审" in first_dump
        assert runtime_token not in first_dump
        assert static_secret not in first_dump

        # 2) 跑题 + 密钥回显：触发 judge_relevance，Prompt 同样零明文。
        captured.clear()
        await grade_answer(
            snapshot=snapshot,
            turn_records=[
                {
                    "query": "本期账单金额？",
                    "final_answer": f"感谢咨询 {runtime_token} {static_secret}",
                }
            ],
            judge_model=judge,
        )
        second_dump = "\n".join(captured)
        assert "答案相关性评审" in second_dump
        assert runtime_token not in second_dump
        assert static_secret not in second_dump
    finally:
        current_secret_values_var.reset(secret_token)
