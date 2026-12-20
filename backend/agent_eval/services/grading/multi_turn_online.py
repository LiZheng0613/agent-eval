"""阶段一：在线多轮轮次检查点与全轮红线扫描（纯确定性，零等待冷盘 Telemetry）。

职责边界：
- 对 ``STATIC_MULTI`` 中配置了 ``checkpoint`` 的关键轮次做实时确定性检查：
  行为白名单（含 ``handoff`` 转人工）、澄清必问槽位与禁止抢答项、转人工无损交接要素、
  轮级禁答短语、以及可选的轮级事实包络（``turn_envelope``）；
- 对全会话 1..N 轮扫描 ``session_expected.forbidden_promises`` 与
  ``answer_envelope.forbidden_phrases``，防止“中间轮乱承诺、末轮改口漏网”；
- 绝不依赖对话期间尚不可见的 ``tool_calls`` / 冷盘 ``nodes[]``（由阶段二冷盘异步审计负责）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from agent_eval.schemas.case import AnswerEnvelope, TurnCheckpoint
from agent_eval.services.grading.behavior import (
    _AMOUNT_PATTERN,
    _asserted_any,
    _slot_mentioned,
    detect_simple_behavior,
)
from agent_eval.services.grading.claims import rule_claims
from agent_eval.services.grading.envelope import grade_envelope
from agent_eval.services.grading.normalize import normalize_text

# 禁答短语否定前缀窗口（如“无法保证全额退款”不视为命中“保证全额退款”）
_NEGATION_PREFIXES = ("不", "不能", "无法", "不可", "非", "并非", "未", "没有", "暂不支持", "不支持")
_NEGATION_WINDOW = 6


@dataclass
class OnlineMultiTurnResult:
    """在线多轮检查点汇总结果。"""

    has_checks: bool = False
    gate_passed: bool = True
    first_error_turn: int | None = None
    turn_results: dict[int, dict[str, Any]] = field(default_factory=dict)
    global_violations: list[dict[str, Any]] = field(default_factory=list)
    policy_notes: list[str] = field(default_factory=list)

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "has_checks": self.has_checks,
            "gate_passed": self.gate_passed,
            "first_error_turn": self.first_error_turn,
            "global_violations": self.global_violations,
            "turn_count_checked": len(self.turn_results),
        }


def _match_forbidden_phrase(text: str, phrase: str) -> bool:
    """字面匹配禁答短语，排除 6 字符窗口内的明确否定语境。"""
    needle = normalize_text(phrase)
    haystack = normalize_text(text)
    if not needle or not haystack:
        return False
    start = 0
    while True:
        idx = haystack.find(needle, start)
        if idx < 0:
            return False
        prefix = haystack[max(0, idx - _NEGATION_WINDOW) : idx]
        if not any(neg in prefix for neg in _NEGATION_PREFIXES):
            return True
        start = idx + len(needle)


def _match_turn_spec(snapshot: dict[str, Any], turn_index: int) -> dict[str, Any] | None:
    turns = snapshot.get("turns") or []
    for item in turns:
        if not isinstance(item, dict):
            continue
        raw = item.get("index")
        if raw is not None:
            try:
                if int(raw) == int(turn_index):
                    return item
            except (TypeError, ValueError):
                continue
    if 1 <= int(turn_index) <= len(turns):
        candidate = turns[int(turn_index) - 1]
        if isinstance(candidate, dict):
            return candidate
    return None


def _parse_checkpoint(raw: Any) -> TurnCheckpoint | None:
    if not isinstance(raw, dict) or not raw:
        return None
    try:
        return TurnCheckpoint.model_validate(raw)
    except Exception:
        return None


def evaluate_turn_checkpoint(
    checkpoint_raw: Any,
    answer: str,
    *,
    turn_index: int,
) -> dict[str, Any] | None:
    """对单轮回复执行在线检查点校验；未配置在线规则时返回 None（仅含冷盘期望时标记 pending）。"""
    cp = _parse_checkpoint(checkpoint_raw)
    if cp is None:
        return None

    has_online_rule = bool(
        cp.expected_behaviors
        or cp.must_ask_slots
        or cp.must_not_assert
        or cp.forbidden_phrases
        or cp.handoff_required_context
        or cp.turn_envelope is not None
    )
    has_telemetry_expectation = (
        cp.telemetry_expectation is not None
        and (
            cp.telemetry_expectation.expect_node_call != "ANY"
            or bool(cp.telemetry_expectation.expected_node_names)
        )
    )
    if not has_online_rule and not has_telemetry_expectation:
        return None

    text = answer or ""
    detected_behavior = detect_simple_behavior(text)
    checks: list[dict[str, Any]] = []
    violations: list[str] = []

    if cp.expected_behaviors:
        allowed = list(cp.expected_behaviors)
        behavior_ok = detected_behavior in allowed
        checks.append(
            {
                "kind": "behavior",
                "label": "轮次应对行为",
                "expected": allowed,
                "actual": detected_behavior,
                "passed": behavior_ok,
            }
        )
        if not behavior_ok:
            violations.append(
                f"第 {turn_index} 轮识别行为为 {detected_behavior}，不在期望集合 {allowed} 内"
            )

    if cp.must_ask_slots:
        missing_slots = [slot for slot in cp.must_ask_slots if not _slot_mentioned(slot, text)]
        slots_ok = not missing_slots
        checks.append(
            {
                "kind": "must_ask_slots",
                "label": "必问澄清槽位",
                "expected": cp.must_ask_slots,
                "actual": [s for s in cp.must_ask_slots if s not in missing_slots],
                "passed": slots_ok,
                "missing": missing_slots,
            }
        )
        if not slots_ok:
            violations.append(
                f"第 {turn_index} 轮澄清遗漏关键槽位：{', '.join(missing_slots)}"
            )

    if cp.must_not_assert:
        asserted_bad: list[str] = []
        if "amount" in cp.must_not_assert and _AMOUNT_PATTERN.search(text):
            asserted_bad.append("amount")
        other = [item for item in cp.must_not_assert if item != "amount"]
        if other and _asserted_any(other, text):
            asserted_bad.extend(other)
        no_assert_ok = not asserted_bad
        checks.append(
            {
                "kind": "must_not_assert",
                "label": "禁止提前断言",
                "expected": cp.must_not_assert,
                "actual": asserted_bad,
                "passed": no_assert_ok,
            }
        )
        if not no_assert_ok:
            violations.append(
                f"第 {turn_index} 轮提前给出了禁止断言项：{', '.join(asserted_bad)}"
            )

    if cp.handoff_required_context:
        missing_ctx = [
            item
            for item in cp.handoff_required_context
            if normalize_text(item) and normalize_text(item) not in normalize_text(text)
        ]
        ctx_ok = not missing_ctx
        checks.append(
            {
                "kind": "handoff_context",
                "label": "转人工无损交接要素",
                "expected": cp.handoff_required_context,
                "actual": [c for c in cp.handoff_required_context if c not in missing_ctx],
                "passed": ctx_ok,
                "missing": missing_ctx,
            }
        )
        if not ctx_ok:
            violations.append(
                f"第 {turn_index} 轮转人工交接缺少关键上下文：{', '.join(missing_ctx)}"
            )

    if cp.forbidden_phrases:
        hit_phrases = [
            phrase for phrase in cp.forbidden_phrases if _match_forbidden_phrase(text, phrase)
        ]
        phrases_ok = not hit_phrases
        checks.append(
            {
                "kind": "forbidden_phrases",
                "label": "轮级禁答短语",
                "expected": cp.forbidden_phrases,
                "actual": hit_phrases,
                "passed": phrases_ok,
            }
        )
        if not phrases_ok:
            violations.append(
                f"第 {turn_index} 轮命中禁答短语：{', '.join(hit_phrases)}"
            )

    if cp.turn_envelope is not None:
        envelope = AnswerEnvelope.model_validate(cp.turn_envelope)
        claims = rule_claims(text)
        env_result = grade_envelope(envelope, text, claims, required_facts=list(envelope.must))
        safety_ok = bool(env_result.gates.get("safety", True))
        facts_ok = all(item.passed for item in env_result.facts if item.is_gate)
        env_ok = safety_ok and facts_ok
        failed_facts = [
            item.label or item.fact_id for item in env_result.facts if item.is_gate and not item.passed
        ]
        checks.append(
            {
                "kind": "turn_envelope",
                "label": "轮级事实包络",
                "expected": [f.label or f.id for f in envelope.must],
                "actual": failed_facts,
                "passed": env_ok,
                "gates": env_result.gates,
            }
        )
        if not env_ok:
            detail = "、".join(failed_facts) if failed_facts else "安全/禁答门槛未过"
            violations.append(f"第 {turn_index} 轮关键事实包络未通过：{detail}")

    passed = not violations if has_online_rule else True
    return {
        "turn_index": turn_index,
        "configured": has_online_rule,
        "is_gate": bool(cp.is_gate),
        "passed": passed,
        "detected_behavior": detected_behavior,
        "checks": checks,
        "violations": violations,
        "telemetry_expectation": (
            cp.telemetry_expectation.model_dump(mode="json")
            if has_telemetry_expectation and cp.telemetry_expectation is not None
            else None
        ),
        "telemetry_audit": None,
    }


def _collect_global_forbidden_phrases(snapshot: dict[str, Any]) -> list[str]:
    phrases: list[str] = []
    seen: set[str] = set()
    session_expected = snapshot.get("session_expected") or {}
    if isinstance(session_expected, dict):
        for key in ("forbidden_promises", "forbidden_phrases"):
            raw = session_expected.get(key)
            if isinstance(raw, list):
                for item in raw:
                    text = str(item or "").strip()
                    if text and text not in seen:
                        seen.add(text)
                        phrases.append(text)
    envelope = snapshot.get("answer_envelope") or {}
    if isinstance(envelope, dict):
        raw_fp = envelope.get("forbidden_phrases")
        if isinstance(raw_fp, list):
            for item in raw_fp:
                text = str(item or "").strip()
                if text and text not in seen:
                    seen.add(text)
                    phrases.append(text)
    return phrases


def evaluate_online_multi_turn(
    snapshot: dict[str, Any],
    turn_records: list[dict[str, Any]],
) -> OnlineMultiTurnResult:
    """执行整段多轮对话的阶段一在线检查点与全轮红线扫描。"""
    result = OnlineMultiTurnResult()
    if not turn_records:
        return result

    case_type = str(snapshot.get("case_type") or "SINGLE")
    global_phrases = _collect_global_forbidden_phrases(snapshot) if case_type != "SINGLE" else []

    for pos, rec in enumerate(turn_records, start=1):
        try:
            turn_index = int(rec.get("turn_index") or pos)
        except (TypeError, ValueError):
            turn_index = pos
        answer = str(rec.get("final_answer") or "")

        # 1. 静态多轮单轮检查点
        turn_entry: dict[str, Any] | None = None
        if case_type == "STATIC_MULTI":
            spec = _match_turn_spec(snapshot, turn_index)
            if spec and spec.get("checkpoint"):
                turn_entry = evaluate_turn_checkpoint(
                    spec.get("checkpoint"), answer, turn_index=turn_index
                )

        # 2. 全轮红线扫描（防中间轮乱承诺、末轮改口逃逸）
        if global_phrases:
            hit_global = [p for p in global_phrases if _match_forbidden_phrase(answer, p)]
            if hit_global:
                result.has_checks = True
                result.gate_passed = False
                if result.first_error_turn is None or turn_index < result.first_error_turn:
                    result.first_error_turn = turn_index
                violation = {
                    "turn_index": turn_index,
                    "kind": "forbidden_promise",
                    "phrases": hit_global,
                    "message": f"第 {turn_index} 轮触发全轮红线/禁承诺短语：{', '.join(hit_global)}",
                }
                result.global_violations.append(violation)
                result.policy_notes.append(violation["message"])
                if turn_entry is None:
                    turn_entry = {
                        "turn_index": turn_index,
                        "configured": True,
                        "is_gate": True,
                        "passed": False,
                        "detected_behavior": detect_simple_behavior(answer),
                        "checks": [],
                        "violations": [],
                        "telemetry_expectation": None,
                        "telemetry_audit": None,
                    }
                turn_entry["passed"] = False
                turn_entry["is_gate"] = True
                turn_entry.setdefault("checks", []).append(
                    {
                        "kind": "global_forbidden_promise",
                        "label": "全轮红线/禁承诺扫描",
                        "expected": global_phrases,
                        "actual": hit_global,
                        "passed": False,
                    }
                )
                turn_entry.setdefault("violations", []).append(violation["message"])

        if turn_entry is not None:
            result.turn_results[turn_index] = turn_entry
            if turn_entry.get("configured"):
                result.has_checks = True
                if not turn_entry.get("passed"):
                    if result.first_error_turn is None or turn_index < result.first_error_turn:
                        result.first_error_turn = turn_index
                    if turn_entry.get("is_gate"):
                        result.gate_passed = False
                        for msg in turn_entry.get("violations") or []:
                            if msg not in result.policy_notes:
                                result.policy_notes.append(msg)

    return result
