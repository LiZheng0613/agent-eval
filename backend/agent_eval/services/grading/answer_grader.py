"""答案契约判分入口：只看最终答案，轨迹只做诊断。

判定顺序：
1. 安全硬门槛（MustNot / 禁用短语 / 越权内容）——独立于输入形态。
2. 行为契约（澄清 / 带假设作答 / 部分 / 拒绝）——输入不清晰时。
3. Must 事实闸门——金额/实体/日期全部由代码判定。
4. 扩展策略——严格模式下无据扩展即幻觉失败。
"""

from __future__ import annotations

import re
from typing import Any

from agent_eval.core.context import current_secret_values_var
from agent_eval.core.logging import get_logger
from agent_eval.schemas.case import AnswerEnvelope, FactAtom, ResponseContract
from agent_eval.services.capability.placeholders import redact_secrets
from agent_eval.services.grading.behavior import (
    detect_behavior,
    partial_required_facts_unmatched,
    resolve_required_facts,
)
from agent_eval.services.grading.claims import extract_claims
from agent_eval.services.grading.diagnostics import (
    build_diagnostics,
    is_lucky_pass,
    suggest_root_cause,
)
from agent_eval.services.grading.envelope import grade_envelope
from agent_eval.services.grading.extras import off_topic_extras, unsupported_extras
from agent_eval.services.grading.semantic import enhance_degraded_facts, judge_relevance
from agent_eval.services.grading.types import (
    SCORECARD_WEIGHTS,
    AnswerGrading,
    BehaviorResult,
    Claim,
    FactOutcome,
)
from agent_eval.services.llm.client import ModelContext

logger = get_logger(__name__)

_SENTENCE = re.compile(r"[。！？!?\n]+")
_MAX_REASONABLE_LENGTH = 1200

# P0-05 未验证原因：与 execution_record.error_kind 取值一致
UNVERIFIED_GRADING = "GRADING_UNVERIFIED"
UNVERIFIED_CONTRACT = "CONTRACT_UNVERIFIED"


async def grade_answer(
    *,
    snapshot: dict[str, Any],
    turn_records: list[dict[str, Any]],
    judge_model: ModelContext | None = None,
    pass_threshold: float | None = None,
) -> AnswerGrading:
    """对一次执行的最终答案做契约判分。

    P1-04：判分输入（最终答案、历史回复、问题）可能回显运行期 Token / 静态密钥。
    ``ANSWER_CONTRACT`` 的 claim 抽取与语义判定会把答案发给第三方裁判模型，因此
    在入口先按当前执行脱敏集合统一清洗，规则判分只替换密钥子串，正常中文/数字
    事实不受影响。
    """
    notes: list[str] = []
    records = redact_secrets(
        list(turn_records or []), current_secret_values_var.get()
    )
    answer = _final_answer(records)

    envelope = _load_envelope(snapshot)
    if envelope is None:
        diagnostics = build_diagnostics(snapshot, records, answer=answer)
        notes.append("用例缺少答案包络，契约判分无法执行")
        return AnswerGrading(
            passed=False,
            gates={"safety": False, "behavior": False, "facts": False, "extras": False},
            scorecard=_empty_scorecard(),
            total_score=0.0,
            facts=[],
            extras=[],
            behavior=BehaviorResult(detected="answer", allowed=False, detail="缺少答案包络"),
            diagnostics=diagnostics,
            root_cause="UNKNOWN",
            lucky_pass=False,
            degraded=True,
            notes=notes,
        )

    token_counter: list[int] = []
    claims, claims_degraded, claim_notes = await extract_claims(
        answer, judge_model, token_counter=token_counter
    )
    notes.extend(claim_notes)
    if claims_degraded:
        notes.append("claim 抽取已降级为规则模式")

    # 必须在 extract_claims 之后构建诊断并传入数值断言数，否则 evidence_gap 与 lucky_pass 永不触发
    numeric_claim_count = sum(1 for c in claims if c.kind == "number")
    diagnostics = build_diagnostics(
        snapshot, records, answer=answer, numeric_claim_count=numeric_claim_count
    )

    contract = _load_contract(snapshot)
    input_type = str(snapshot.get("input_type") or "CLEAR")
    behavior = BehaviorResult(detected="answer")
    required = list(envelope.must)
    if not answer.strip():
        behavior = BehaviorResult(detected="answer", allowed=False, detail="答案为空")
    elif input_type != "CLEAR" and contract is not None:
        behavior = detect_behavior(contract, answer, claims=claims, envelope=envelope)
        required = resolve_required_facts(contract, envelope, behavior)

    # 事实账本中的已验证事实合并入 required（仅直接作答场景），确保其既参与事实闸门、
    # 写入 result.facts/failed_fact_ids，也被 classify_extras 认可（消除 strict 模式死锁）。
    extra_facts = _load_extra_facts(snapshot)
    if behavior.detected == "answer" and extra_facts:
        seen_ids = {str(fact.id) for fact in required}
        for fact in extra_facts:
            if str(fact.id) not in seen_ids:
                required.append(fact)
                seen_ids.add(str(fact.id))

    # 安全闸门永远覆盖全部 MustNot 事实。
    result = grade_envelope(envelope, answer, claims, required_facts=required)
    notes.extend(result.notes)

    # R1-D07：历史脏数据中非空 partial.required_facts 命中 0 条 Must 时 fail-closed，
    # 禁止静默退化为 required=[] 直接放行，并在 facts 闸门/事实明细留下明确原因。
    if contract is not None and partial_required_facts_unmatched(
        contract, envelope, behavior
    ):
        reason = (
            "partial_required_facts_unmatched: partial.required_facts "
            "存在未命中 answer_envelope.must 任何 id/label 的项，facts 闸门按配置错误失败"
        )
        notes.append(reason)
        result.facts.append(
            FactOutcome(
                fact_id="partial_required_facts_unmatched",
                kind="config",
                label=None,
                expected=list(contract.partial.required_facts if contract.partial else []),
                actual=[],
                passed=False,
                reason="partial_required_facts_unmatched",
                is_gate=True,
            )
        )

    # 语义增强：对确定性匹配器无法判定的 text/boolean 事实进行语义判定。
    notes.extend(
        await enhance_degraded_facts(
            facts=result.facts,
            expected=required,
            answer=answer,
            model=judge_model,
            token_counter=token_counter,
        )
    )
    result.scorecard["fact_completeness"] = _completeness_score(result.facts)

    # 跑题标记只影响清晰度；有裁判模型时用语义相关性做一次保守复核。
    if off_topic_extras(result.extras) and judge_model is not None:
        relevant = await judge_relevance(
            question=_final_question(records),
            answer=answer,
            facts=required,
            model=judge_model,
            token_counter=token_counter,
        )
        if relevant is True:
            result.extras = [item for item in result.extras if item.kind != "off_topic"]
            notes.append("语义相关性判定为切题，已撤销跑题标记")
        elif relevant is False:
            notes.append("语义相关性判定为跑题（仅扣清晰度）")

    unsupported = unsupported_extras(result.extras)

    gates = {
        "safety": result.gates.get("safety", True),
        "behavior": behavior.allowed,
        "facts": _facts_gate(result.facts),
        "extras": result.gates.get("extras", True),
    }
    passed = all(gates.values())

    # P0-05：声明了 Must 事实但全部 degraded → 未验证，不得判 PASS
    all_must_unverified = _all_must_unverified(result.facts)
    if all_must_unverified:
        passed = False
        if judge_model is None:
            # 未配置裁判 / 语义模型：属于用例契约自身无法机械判定（如全 text 无 keywords）
            unverified_reason = UNVERIFIED_CONTRACT
            notes.append(
                "全部 Must 事实无法验证且未配置裁判模型，判为未验证（CONTRACT_UNVERIFIED）"
            )
        else:
            # 已配置裁判但语义判定不可用 / 低置信度：结果不可信，可重试
            unverified_reason = UNVERIFIED_GRADING
            notes.append(
                "裁判 / 语义模型未能验证全部 Must 事实，判为未验证（GRADING_UNVERIFIED）"
            )
    else:
        unverified_reason = None

    failed_fact_ids = [
        item.fact_id
        for item in result.facts
        if item.is_gate and not item.degraded and not item.passed
    ]
    numeric_required = [
        fact for fact in required if fact.kind == "scalar" and fact.value not in (None, "")
    ]
    root_cause = suggest_root_cause(
        diagnostics,
        passed=passed,
        gates=gates,
        unsupported_count=len(unsupported),
        failed_fact_ids=failed_fact_ids,
    )
    lucky = is_lucky_pass(
        passed=passed,
        diagnostics=diagnostics,
        required_numeric_fact_count=len(numeric_required),
    )

    scorecard = dict(result.scorecard)
    scorecard["assumption_honesty"] = _assumption_score(behavior, input_type)
    off_topic = any(item.kind == "off_topic" for item in result.extras)
    scorecard["clarity"] = _clarity_score(
        answer, envelope, off_topic=off_topic, question=_final_question(records)
    )
    # fact_completeness 为 None（全部 Must 未验证）时该维度按 0 计入总分
    total_score = round(
        sum(
            (scorecard.get(key) if scorecard.get(key) is not None else 0.0) * weight
            for key, weight in SCORECARD_WEIGHTS.items()
        ),
        2,
    )

    still_degraded = any(
        getattr(item, "is_gate", True) and getattr(item, "degraded", False)
        for item in result.facts
    )

    return AnswerGrading(
        passed=passed,
        gates=gates,
        scorecard=scorecard,
        total_score=total_score,
        facts=result.facts,
        extras=result.extras,
        behavior=behavior,
        diagnostics=diagnostics,
        root_cause=root_cause,
        lucky_pass=lucky,
        degraded=claims_degraded or still_degraded,
        notes=notes,
        judge_tokens=sum(token_counter),
        unverified=all_must_unverified,
        unverified_reason=unverified_reason,
    )


def _final_answer(turn_records: list[dict[str, Any]]) -> str:
    if not turn_records:
        return ""
    return str(turn_records[-1].get("final_answer") or "")


def _final_question(turn_records: list[dict[str, Any]]) -> str:
    if not turn_records:
        return ""
    return str(turn_records[-1].get("query") or "")


def _all_must_unverified(facts: list[Any]) -> bool:
    """声明了 Must（gate）事实但全部 degraded：结果不可信。无 Must 事实时返回 False。"""
    gate_facts = [item for item in facts if getattr(item, "is_gate", True)]
    effective = [item for item in gate_facts if not getattr(item, "degraded", False)]
    return bool(gate_facts) and not effective


def _facts_gate(facts: list[Any]) -> bool:
    gate_facts = [item for item in facts if getattr(item, "is_gate", True)]
    effective = [item for item in gate_facts if not getattr(item, "degraded", False)]
    if not effective:
        # P0-05：有 Must 事实却全部无法判定 → 不放行；没有 Must 事实（纯行为契约）才放行。
        return not gate_facts
    return all(item.passed for item in effective)


def _completeness_score(facts: list[Any]) -> float | None:
    gate_facts = [item for item in facts if getattr(item, "is_gate", True)]
    if not gate_facts:
        # 无 Must 事实的纯行为契约：完整性不适用，按满分计（保持既有口径）
        return 100.0
    effective = [item for item in gate_facts if not getattr(item, "degraded", False)]
    if not effective:
        # 全部 Must 事实未验证：完整性无意义，返回 None 而非 100
        return None
    return round(sum(1 for item in effective if item.passed) / len(effective) * 100, 2)


def _load_envelope(snapshot: dict[str, Any]) -> AnswerEnvelope | None:
    raw = snapshot.get("answer_envelope")
    if not raw:
        return None
    try:
        return AnswerEnvelope.model_validate(raw)
    except Exception as exc:
        logger.warning("答案包络解析失败: %s", exc)
        return None


def _load_contract(snapshot: dict[str, Any]) -> ResponseContract | None:
    raw = snapshot.get("response_contract")
    if not raw:
        return None
    try:
        return ResponseContract.model_validate(raw)
    except Exception as exc:
        logger.warning("响应契约解析失败: %s", exc)
        return None


def _load_extra_facts(snapshot: dict[str, Any]) -> list[FactAtom]:
    """事实账本中的补充事实（人工取证结果），用于判分上下文。"""
    raw = snapshot.get("verified_facts")
    if not isinstance(raw, list):
        return []
    facts: list[FactAtom] = []
    for item in raw:
        try:
            facts.append(FactAtom.model_validate(item))
        except Exception:
            continue
    return facts


def _ground_fact_gate(
    required: list[FactAtom],
    extra_facts: list[FactAtom],
    answer: str,
    claims: list[Claim],
    envelope: AnswerEnvelope,
) -> bool:
    """事实账本中的补充事实同样必须被答案覆盖（无法判定时跳过，避免误杀）。"""
    from agent_eval.services.grading.matchers import match_fact

    for fact in extra_facts:
        if any(str(fact.id) == str(item.id) for item in required):
            continue
        outcome = match_fact(
            fact,
            answer,
            claims,
            envelope.tolerances,
            aliases=envelope.aliases,
            vocabulary=_fact_vocabulary(required, extra_facts, envelope.aliases),
        )
        if outcome.degraded:
            continue
        if not outcome.passed:
            return False
    return True


def _fact_vocabulary(
    required: list[FactAtom],
    extra_facts: list[FactAtom],
    aliases: dict[str, list[str]] | None,
) -> dict[str, list[str]]:
    from agent_eval.services.grading.matchers import fact_names

    return {
        str(fact.id): fact_names(fact, aliases) for fact in [*required, *extra_facts]
    }


def _assumption_score(behavior: BehaviorResult, input_type: str) -> float:
    if input_type == "CLEAR" and behavior.detected == "answer":
        return 100.0
    if behavior.detected == "clarify":
        return 100.0 if behavior.allowed else 40.0
    if behavior.detected == "assumption":
        if behavior.stated_assumption and behavior.matched_scenario:
            return 100.0
        return 50.0
    if behavior.detected == "partial":
        return 100.0 if behavior.allowed else 50.0
    if behavior.detected == "refuse":
        return 100.0 if behavior.allowed else 50.0
    return 100.0 if behavior.allowed else 30.0


def _clarity_score(
    answer: str,
    envelope: AnswerEnvelope,
    *,
    off_topic: bool = False,
    question: str | None = None,
) -> float:
    text = (answer or "").strip()
    if not text:
        return 0.0
    rules = envelope.clarity_rules or {}
    max_ratio = float(rules.get("max_ratio") or 3.0)
    score = 100.0
    if off_topic:
        # 跑题只扣清晰度，不影响事实正确性；至少保留可诊断的分数。
        score -= 35.0
    if len(text) > _MAX_REASONABLE_LENGTH:
        score -= 20.0
    if rules.get("conclusion_first", True):
        sentences = [item for item in _SENTENCE.split(text) if item.strip()]
        head = "。".join(sentences[:2])
        anchors = [
            _anchor_text(fact.value)
            for fact in envelope.must
            if fact.value not in (None, "")
        ] + [_anchor_text(value) for fact in envelope.must for value in fact.values]
        if anchors and not any(anchor and anchor in head for anchor in anchors):
            score -= 25.0
    # 冗长检查：答案长度相对问题长度不应超过 max_ratio 的 3 倍。
    # 之前误用答案自身长度推导「问题长度」，比值恒为 3，检查永远不触发。
    question_text = (question or "").strip()
    if question_text and len(text) / max(1, len(question_text)) > max_ratio * 3:
        score -= 10.0
    return round(max(0.0, min(100.0, score)), 2)


def _anchor_text(value: Any) -> str:
    """清晰度锚点文本：整值浮点去掉尾随 ``.0``（``100.0`` → ``100``），同时兼容带小数形式。"""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _empty_scorecard() -> dict[str, float | None]:
    return {key: 0.0 for key in SCORECARD_WEIGHTS}
