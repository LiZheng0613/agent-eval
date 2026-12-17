"""语义等价与相关性增强（可选，LLM 不可用时保持确定性降级）。

定位：
- 仅用于确定性匹配器无法判定（``degraded``）的 text / boolean 事实；
- LLM 判定为等价时才「放行」，判定为不等价时保持降级，避免误杀；
- 跑题标记只影响清晰度，语义判定为切题时撤销标记。
"""

from __future__ import annotations

from typing import Any

from agent_eval.core.context import current_secret_values_var
from agent_eval.core.logging import get_logger
from agent_eval.schemas.case import FactAtom
from agent_eval.services.capability.placeholders import redact_secrets
from agent_eval.services.grading.prompts import (
    RELEVANCE_SYSTEM,
    RELEVANCE_USER,
    SEMANTIC_EQUIVALENCE_SYSTEM,
    SEMANTIC_EQUIVALENCE_USER,
)
from agent_eval.services.grading.types import FactOutcome
from agent_eval.services.llm.client import LLMClient, LLMError, ModelContext
from agent_eval.services.llm.json_parser import parse_json_object

logger = get_logger(__name__)

DEFAULT_CONFIDENCE = 0.7


async def enhance_degraded_facts(
    *,
    facts: list[FactOutcome],
    expected: list[FactAtom],
    answer: str,
    model: ModelContext | None,
    confidence_threshold: float = DEFAULT_CONFIDENCE,
    token_counter: list[int] | None = None,
) -> list[str]:
    """只对 degraded 的 text/boolean 事实做保守语义判定；返回诊断备注。"""
    notes: list[str] = []
    if model is None or not (answer or "").strip():
        return notes
    expected_map = {str(fact.id): fact for fact in expected}
    for outcome in facts:
        if not outcome.degraded or outcome.kind not in {"text", "boolean"}:
            continue
        factor = expected_map.get(str(outcome.fact_id))
        if factor is None:
            continue
        verdict = await _equivalence(
            factor, answer, model, confidence_threshold, token_counter=token_counter
        )
        if verdict is None:
            continue
        if verdict:
            outcome.passed = True
            outcome.degraded = False
            outcome.reason = "语义等价判定通过"
            notes.append(f"事实 {outcome.fact_id} 经语义判定放行")
        else:
            # 高置信度明确不等价时收敛为真实失败（模型不可用/低置信度已返回 None 保持降级）
            outcome.passed = False
            outcome.degraded = False
            outcome.reason = "语义判定与期望不等价"
            notes.append(f"事实 {outcome.fact_id} 语义判定不等价，判为未命中")
    return notes


async def judge_relevance(
    *,
    question: str,
    answer: str,
    facts: list[FactAtom],
    model: ModelContext | None,
    confidence_threshold: float = DEFAULT_CONFIDENCE,
    token_counter: list[int] | None = None,
) -> bool | None:
    """返回 True/False；无法判断或置信度不足时返回 None。"""
    if model is None or not (answer or "").strip():
        return None
    fact_lines = "\n".join(_describe_fact(fact) for fact in facts) or "（无）"
    # P1-04：内部兜底，问题/答案/期望事实在拼装 Prompt 前统一脱敏。
    secrets = current_secret_values_var.get()
    prompt = RELEVANCE_USER.format(
        question=redact_secrets(question or "（未提供）", secrets),
        answer=redact_secrets(answer, secrets),
        facts=redact_secrets(fact_lines, secrets),
    )
    data = await _chat_json(model, RELEVANCE_SYSTEM, prompt, token_counter=token_counter)
    if data is None:
        return None
    value = data.get("relevant")
    if not isinstance(value, bool):
        return None
    confidence = _confidence(data)
    if confidence is not None and confidence < confidence_threshold:
        return None
    return value


async def _equivalence(
    fact: FactAtom,
    answer: str,
    model: ModelContext,
    confidence_threshold: float,
    *,
    token_counter: list[int] | None = None,
) -> bool | None:
    # P1-04：内部兜底，答案与期望事实在拼装 Prompt 前统一脱敏。
    secrets = current_secret_values_var.get()
    prompt = SEMANTIC_EQUIVALENCE_USER.format(
        label=redact_secrets(fact.label or fact.id, secrets),
        kind=str(fact.kind),
        expected=redact_secrets(_expected_text(fact), secrets),
        answer=redact_secrets(answer, secrets),
    )
    data = await _chat_json(
        model, SEMANTIC_EQUIVALENCE_SYSTEM, prompt, token_counter=token_counter
    )
    if data is None:
        return None
    value = data.get("equivalent")
    if not isinstance(value, bool):
        return None
    confidence = _confidence(data)
    if confidence is not None and confidence < confidence_threshold:
        return None
    return value


async def _chat_json(
    model: ModelContext,
    system: str,
    user: str,
    *,
    token_counter: list[int] | None = None,
) -> dict[str, Any] | None:
    try:
        async with LLMClient(model) as client:
            result = await client.chat(
                [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                json_mode=True,
                temperature=0.0,
            )
        if token_counter is not None:
            token_counter.append(int(result.prompt_tokens or 0) + int(result.completion_tokens or 0))
        data = parse_json_object(result.content)
    except LLMError as exc:
        if not exc.retryable:
            # D4-04：401/403/4xx 等不可重试的模型错误不得被降级为可重试的
            # GRADING_UNVERIFIED（会白白触发任务级重跑且掩盖真实根因），原样抛出
            # 交由 error_policy 归类为 BUSINESS。
            raise
        logger.warning("语义判定降级: %s", exc)
        return None
    except Exception as exc:
        logger.warning("语义判定降级: %s", exc)
        return None
    return data if isinstance(data, dict) else None


def _expected_text(fact: FactAtom) -> str:
    parts: list[str] = []
    if fact.keywords:
        parts.append("关键词：" + "、".join(fact.keywords))
    if fact.values:
        parts.append("候选值：" + "、".join(fact.values))
    if fact.value not in (None, ""):
        parts.append(f"期望值：{fact.value}")
    return "；".join(parts) or "（未提供）"


def _describe_fact(fact: FactAtom) -> str:
    return f"- {fact.label or fact.id}（{fact.kind}）：{_expected_text(fact)}"


def _confidence(data: dict[str, Any]) -> float | None:
    raw = data.get("confidence")
    if raw is None:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None
