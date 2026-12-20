"""混合裁决引擎中的 LLM 软裁决：多裁判交叉裁决 + 红线策略。"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any
from weakref import WeakKeyDictionary

from agent_eval.core.config import settings
from agent_eval.core.context import current_secret_values_var
from agent_eval.core.logging import get_logger
from agent_eval.services.adapter.renderer import format_history, render_prompt
from agent_eval.services.capability.placeholders import redact_secrets
from agent_eval.services.llm.client import LLMClient, LLMError, ModelContext
from agent_eval.services.llm.retry import chat_json

logger = get_logger(__name__)

#: ARCH-008：按事件循环懒绑定的进程级裁判并发信号量，防止集中返回击穿 LLM 网关。
_judge_semaphores: WeakKeyDictionary[Any, asyncio.Semaphore] = WeakKeyDictionary()


def _judge_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    semaphore = _judge_semaphores.get(loop)
    if semaphore is None:
        semaphore = asyncio.Semaphore(
            max(1, int(settings.llm_judge_max_concurrency))
        )
        _judge_semaphores[loop] = semaphore
    return semaphore

DIMENSION_MAX: dict[str, float] = {
    "data_accuracy": 40,
    "logic_consistency": 30,
    "goal_completion": 20,
    "tone_clarity": 10,
}

DIMENSION_LABELS: dict[str, str] = {
    "data_accuracy": "数据准确性与防幻觉",
    "logic_consistency": "取数口径与逻辑一致性",
    "goal_completion": "目标达成与主动澄清",
    "tone_clarity": "服务规范与话术清晰度",
}


@dataclass
class JudgeOutcome:
    model_id: int | None
    model_name: str
    pass_flag: bool
    total_score: float
    dimension_scores: dict[str, float]
    error_tags: list[str]
    reason: str
    raw_response: dict[str, Any]
    judge_prompt: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    policy_notes: list[str] = field(default_factory=list)
    turn_index: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id,
            "model_name": self.model_name,
            "pass": self.pass_flag,
            "total_score": self.total_score,
            "dimension_scores": self.dimension_scores,
            "error_tags": self.error_tags,
            "reason": self.reason,
            "policy_notes": self.policy_notes,
            "turn_index": self.turn_index,
        }


@dataclass
class TurnGradeOutcome:
    """静态多轮单轮聚合裁决结果（供 TurnTrace 轮次判分裂落库）。"""

    turn_index: int
    pass_flag: bool | None
    judge_passed: bool
    rule_passed: bool
    total_score: float | None
    dimension_scores: dict[str, float] | None
    error_tags: list[str] | None
    reason: str
    policy_notes: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    judge_tokens: int = 0
    judge_count: int = 0
    judge_total: int = 0
    judge_incomplete: bool = False
    incomplete_fatal: bool = False
    all_judges_agree: bool | None = None
    outcomes: list[JudgeOutcome] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "turn_index": self.turn_index,
            "pass_flag": self.pass_flag,
            "judge_passed": self.judge_passed,
            "rule_passed": self.rule_passed,
            "total_score": self.total_score,
            "dimension_scores": self.dimension_scores,
            "error_tags": self.error_tags,
            "reason": self.reason,
            "policy_notes": self.policy_notes,
            "errors": self.errors,
            "judge_tokens": self.judge_tokens,
            "judge_count": self.judge_count,
            "judge_total": self.judge_total,
            "judge_incomplete": self.judge_incomplete,
            "incomplete_fatal": self.incomplete_fatal,
            "all_judges_agree": self.all_judges_agree,
        }


def _static_turn_index(item: dict[str, Any], position: int) -> int:
    raw = item.get("index") if isinstance(item, dict) else None
    if raw is not None:
        try:
            return int(raw)
        except (TypeError, ValueError):
            pass
    return position


def _match_static_turn(
    snapshot: dict[str, Any], turn_index: int
) -> dict[str, Any] | None:
    """按轮次匹配静态多轮用例快照中的轮次配置。

    优先按 ``item.index`` 精确匹配；快照未写 ``index`` 时按位置兜底。
    """
    turns = snapshot.get("turns") or []
    for item in turns:
        if not isinstance(item, dict):
            continue
        raw = item.get("index")
        if raw is None:
            continue
        try:
            if int(raw) == int(turn_index):
                return item
        except (TypeError, ValueError):
            continue
    if 1 <= int(turn_index) <= len(turns):
        candidate = turns[int(turn_index) - 1]
        if isinstance(candidate, dict) and candidate.get("index") is None:
            return candidate
    return None


def _append_turn_expectation_parts(
    parts: list[str],
    turn: dict[str, Any] | None,
    *,
    turn_index: int | None = None,
) -> None:
    if not isinstance(turn, dict):
        return
    prefix = f"第 {turn_index} 轮" if turn_index is not None else "本轮"
    if turn.get("expected_answer"):
        parts.append(f"【{prefix}预期口径】{turn['expected_answer']}")
    if turn.get("expected_rules"):
        parts.append(
            f"【{prefix}规则】"
            + json.dumps(turn["expected_rules"], ensure_ascii=False)
        )
    if turn.get("notes"):
        parts.append(f"【{prefix}备注】{turn['notes']}")


def build_expected_text(snapshot: dict[str, Any]) -> str:
    """根据用例类型拼装喂给裁判的预期口径。"""
    case_type = snapshot.get("case_type")
    parts: list[str] = []
    if snapshot.get("user_goal"):
        parts.append(f"【测试目标】{snapshot['user_goal']}")
    if snapshot.get("expected_answer"):
        parts.append(f"【预期口径】{snapshot['expected_answer']}")
    if case_type == "STATIC_MULTI":
        for position, turn in enumerate(snapshot.get("turns") or [], start=1):
            if isinstance(turn, dict):
                _append_turn_expectation_parts(
                    parts,
                    turn,
                    turn_index=_static_turn_index(turn, position),
                )
        session_expected = snapshot.get("session_expected") or {}
        if session_expected.get("expected_answer"):
            parts.append(f"【会话级预期】{session_expected['expected_answer']}")
        if session_expected.get("expected_rules"):
            parts.append(
                "【会话级规则】"
                + json.dumps(session_expected["expected_rules"], ensure_ascii=False)
            )
    if snapshot.get("expected_rules"):
        parts.append(
            "【规则硬校验期望】" + json.dumps(snapshot["expected_rules"], ensure_ascii=False)
        )
    if snapshot.get("hidden_context"):
        parts.append(
            "【隐藏信息（正确答案应覆盖）】"
            + json.dumps(snapshot["hidden_context"], ensure_ascii=False)
        )
    if not parts:
        parts.append("以完整对话是否解决用户诉求、数据是否自洽为准。")
    return "\n".join(parts)


def build_turn_expected_text(
    snapshot: dict[str, Any],
    turn_index: int,
    *,
    total_turns: int,
    is_last_turn: bool,
) -> str:
    """构造静态多轮指定轮次的预期口径（仅注入本轮 + 会话级背景/最终预期）。"""
    parts: list[str] = [f"【当前评判轮次】第 {turn_index} / {total_turns} 轮"]
    if snapshot.get("user_goal"):
        parts.append(f"【测试目标】{snapshot['user_goal']}")
    turn = _match_static_turn(snapshot, turn_index)
    _append_turn_expectation_parts(parts, turn, turn_index=turn_index)
    session_expected = snapshot.get("session_expected") or {}
    if isinstance(session_expected, dict):
        session_prefix = "会话级最终预期（必检）" if is_last_turn else "会话级预期（背景参考）"
        session_rules_prefix = (
            "会话级最终规则（必检）" if is_last_turn else "会话级规则（背景参考）"
        )
        if session_expected.get("expected_answer"):
            parts.append(f"【{session_prefix}】{session_expected['expected_answer']}")
        if session_expected.get("expected_rules"):
            parts.append(
                f"【{session_rules_prefix}】"
                + json.dumps(session_expected["expected_rules"], ensure_ascii=False)
            )
    if snapshot.get("expected_rules"):
        parts.append(
            "【规则硬校验期望】" + json.dumps(snapshot["expected_rules"], ensure_ascii=False)
        )
    if snapshot.get("hidden_context"):
        parts.append(
            "【隐藏信息（正确答案应覆盖）】"
            + json.dumps(snapshot["hidden_context"], ensure_ascii=False)
        )
    if len(parts) == 1:
        parts.append("以本轮回复是否解决该轮用户诉求、数据是否自洽为准。")
    return "\n".join(parts)


def _merge_context_variables(
    snapshot: dict[str, Any],
    env_variables: dict[str, Any] | None,
) -> dict[str, Any]:
    """合并裁判可见的变量上下文（环境变量池 < 用例 request_variables）。

    执行环境上配置的变量池是该环境下所有用例共享的全局变量（全局覆盖配置入口），
    用例自身的 request_variables 优先级更高，同名键覆盖环境池值。这里返回合并后的
    完整上下文，既用于 ``{{request_variables}}`` JSON 输出，也作为扁平变量暴露给
    自定义裁判模板（如 ``{{ MY_RULE }}``）。
    """
    merged: dict[str, Any] = {}
    if isinstance(env_variables, dict):
        merged.update(
            {str(key): value for key, value in env_variables.items() if str(key)}
        )
    case_vars = snapshot.get("request_variables")
    if isinstance(case_vars, dict):
        merged.update(
            {str(key): value for key, value in case_vars.items() if str(key)}
        )
    return merged


def build_judge_variables(
    snapshot: dict[str, Any],
    turn_records: list[dict[str, Any]],
    termination_status: str,
    *,
    env_variables: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """构造裁判模板变量。

    P1-04：裁判模型是第三方 LLM，绝不能在 Prompt 中看到用户系统回显的运行期
    Token / 静态模板凭据。这里在源头用当前执行密钥全集脱敏对话历史、白盒数据
    与预期口径，``_finalize`` 落库前仍会再做一次纵深脱敏。

    环境变量上下文：执行环境变量池（全局配置）与用例 ``request_variables``
    按「用例优先、环境池兜底」合并后注入裁判上下文，避免裁判忽略环境变量
    导致全局配置/全局覆盖不生效。
    """
    secrets: set[str] = set(current_secret_values_var.get())
    history: list[dict[str, str]] = []
    raw_db_data: list[Any] = []
    for item in turn_records:
        history.append(
            {
                "role": "user",
                "content": redact_secrets(item.get("query") or "", secrets),
            }
        )
        history.append(
            {
                "role": "assistant",
                "content": redact_secrets(item.get("final_answer") or "", secrets),
            }
        )
        if item.get("raw_db_data") is not None:
            raw_db_data.append(
                {
                    "turn": item.get("turn_index"),
                    "raw_db_data": redact_secrets(item.get("raw_db_data"), secrets),
                }
            )
    case_type = str(snapshot.get("case_type") or "SINGLE")
    raw_max_turns = snapshot.get("max_turns")
    if raw_max_turns:
        effective_max_turns = int(raw_max_turns)
    elif case_type == "DYNAMIC_MULTI":
        effective_max_turns = 5
    elif case_type == "STATIC_MULTI":
        effective_max_turns = len(snapshot.get("turns") or []) or len(turn_records) or 1
    else:
        effective_max_turns = 1
    first_query = next(
        (
            redact_secrets(str(item.get("query") or ""), secrets)
            for item in turn_records
            if item.get("query")
        ),
        "",
    )
    final_answer = next(
        (
            redact_secrets(str(item.get("final_answer") or ""), secrets)
            for item in reversed(turn_records)
            if item.get("final_answer")
        ),
        "",
    )
    case_tags = snapshot.get("tags") or []
    context_vars = _merge_context_variables(snapshot, env_variables)
    variables = {
        "case_type": case_type,
        "case_name": str(snapshot.get("name") or ""),
        "case_code": str(snapshot.get("code") or ""),
        "case_tags": "、".join(str(tag) for tag in case_tags) if case_tags else "",
        "first_query": first_query,
        "final_answer": final_answer,
        "user_goal": redact_secrets(str(snapshot.get("user_goal") or ""), secrets),
        "persona_description": redact_secrets(
            str(snapshot.get("persona_description") or ""), secrets
        ),
        "request_variables": redact_secrets(
            json.dumps(context_vars, ensure_ascii=False, default=str), secrets
        )
        if context_vars
        else "{}",
        "chat_history": format_history(history, style="text"),
        "raw_db_data": redact_secrets(
            json.dumps(raw_db_data, ensure_ascii=False, default=str), secrets
        )
        if raw_db_data
        else "（本轮未采集到白盒取数明细）",
        "expected_answer": redact_secrets(build_expected_text(snapshot), secrets),
        "actual_turns": len(turn_records),
        "max_turns": effective_max_turns,
        "termination_status": termination_status,
    }
    # 扁平变量上下文：允许自定义裁判模板直接引用 {{ KEY }}（含环境变量池与用例变量）。
    # 内置裁判变量优先级更高，避免环境/用例变量意外覆盖 chat_history 等核心字段。
    for key, value in context_vars.items():
        if (
            key not in variables
            and key.isidentifier()
            and not key.startswith("_")
        ):
            variables[key] = redact_secrets(value, secrets)
    return variables


def _turn_record_index(item: dict[str, Any], position: int) -> int:
    raw = item.get("turn_index") if isinstance(item, dict) else None
    if raw is not None:
        try:
            return int(raw)
        except (TypeError, ValueError):
            pass
    return position


def _prefix_records_for_turn(
    turn_records: list[dict[str, Any]], turn_index: int
) -> list[dict[str, Any]]:
    prefix: list[dict[str, Any]] = []
    for position, item in enumerate(turn_records, start=1):
        current_index = _turn_record_index(item, position)
        if current_index <= int(turn_index):
            prefix.append(item)
    return prefix


def build_turn_judge_variables(
    snapshot: dict[str, Any],
    turn_records: list[dict[str, Any]],
    turn_index: int,
    termination_status: str,
    *,
    env_variables: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """构造静态多轮第 ``turn_index`` 轮的裁判变量。

    - 只注入截至本轮的前缀对话历史与白盒取数，绝不泄漏后续轮次；
    - ``final_answer`` 固定为本轮回复，并暴露 ``current_turn`` / ``current_query``；
    - P1-04：预期口径、历史、白盒取数、变量上下文统一源头脱敏。
    """
    secrets: set[str] = set(current_secret_values_var.get())
    prefix = _prefix_records_for_turn(turn_records, turn_index)
    history: list[dict[str, str]] = []
    raw_db_data: list[Any] = []
    for position, item in enumerate(prefix, start=1):
        history.append(
            {
                "role": "user",
                "content": redact_secrets(str(item.get("query") or ""), secrets),
            }
        )
        history.append(
            {
                "role": "assistant",
                "content": redact_secrets(str(item.get("final_answer") or ""), secrets),
            }
        )
        if item.get("raw_db_data") is not None:
            raw_db_data.append(
                {
                    "turn": _turn_record_index(item, position),
                    "raw_db_data": redact_secrets(item.get("raw_db_data"), secrets),
                }
            )
    current_record: dict[str, Any] | None = None
    for position, item in enumerate(turn_records, start=1):
        if _turn_record_index(item, position) == int(turn_index):
            current_record = item
            break
    if current_record is None and prefix:
        current_record = prefix[-1]
    current_query = redact_secrets(
        str((current_record or {}).get("query") or ""), secrets
    )
    final_answer = redact_secrets(
        str((current_record or {}).get("final_answer") or ""), secrets
    )
    case_type = str(snapshot.get("case_type") or "STATIC_MULTI")
    raw_max_turns = snapshot.get("max_turns")
    if case_type == "STATIC_MULTI":
        effective_max_turns = (
            len(snapshot.get("turns") or []) or len(turn_records) or 1
        )
    elif raw_max_turns:
        effective_max_turns = int(raw_max_turns)
    else:
        effective_max_turns = 1
    first_query = next(
        (
            redact_secrets(str(item.get("query") or ""), secrets)
            for item in prefix
            if item.get("query")
        ),
        "",
    )
    case_tags = snapshot.get("tags") or []
    context_vars = _merge_context_variables(snapshot, env_variables)
    expected_text = build_turn_expected_text(
        snapshot,
        int(turn_index),
        total_turns=effective_max_turns,
        is_last_turn=int(turn_index) >= effective_max_turns,
    )
    variables = {
        "case_type": case_type,
        "case_name": str(snapshot.get("name") or ""),
        "case_code": str(snapshot.get("code") or ""),
        "case_tags": "、".join(str(tag) for tag in case_tags) if case_tags else "",
        "first_query": first_query,
        "final_answer": final_answer,
        "current_turn": int(turn_index),
        "current_query": current_query,
        "user_goal": redact_secrets(str(snapshot.get("user_goal") or ""), secrets),
        "persona_description": redact_secrets(
            str(snapshot.get("persona_description") or ""), secrets
        ),
        "request_variables": redact_secrets(
            json.dumps(context_vars, ensure_ascii=False, default=str), secrets
        )
        if context_vars
        else "{}",
        "chat_history": format_history(history, style="text"),
        "raw_db_data": redact_secrets(
            json.dumps(raw_db_data, ensure_ascii=False, default=str), secrets
        )
        if raw_db_data
        else "（本轮未采集到白盒取数明细）",
        "expected_answer": redact_secrets(expected_text, secrets),
        "actual_turns": len(prefix),
        "max_turns": effective_max_turns,
        "termination_status": termination_status,
    }
    for key, value in context_vars.items():
        if key not in variables and key.isidentifier() and not key.startswith("_"):
            variables[key] = redact_secrets(value, secrets)
    return variables


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def coerce_judgement(
    data: dict[str, Any],
    *,
    termination_status: str,
    threshold: float,
) -> tuple[bool, float, dict[str, float], list[str], str, list[str]]:
    """把裁判原始 JSON 规整为可信分数，并施加红线策略。"""
    notes: list[str] = []
    raw_dims = data.get("dimension_scores") or {}
    dimensions: dict[str, float] = {}
    for name, maximum in DIMENSION_MAX.items():
        try:
            value = float(raw_dims.get(name, 0) or 0)
        except (TypeError, ValueError):
            value = 0.0
        dimensions[name] = round(_clamp(value, 0, maximum), 2)

    try:
        total = float(data.get("total_score") or 0)
    except (TypeError, ValueError):
        total = 0.0
    dim_sum = sum(dimensions.values())
    if dim_sum > 0 and (total <= 0 or abs(total - dim_sum) > 15):
        if total > 0:
            notes.append(f"总分与维度分不一致，已按维度合计校正为 {round(dim_sum, 2)}")
        total = dim_sum
    elif dim_sum == 0 and total > 0:
        scale = total / 100.0
        dimensions = {
            name: round(maximum * scale, 2) for name, maximum in DIMENSION_MAX.items()
        }
        notes.append("裁判未返回维度分，已按总分等比折算")
    total = round(_clamp(total, 0, 100), 2)

    raw_pass = data.get("pass")
    passed = bool(raw_pass) if isinstance(raw_pass, bool) else total >= threshold

    tags = [str(tag) for tag in (data.get("error_tags") or []) if str(tag).strip()]
    reason = str(data.get("reason") or "")

    # 红线 1：数据准确性 0 分 => 不通过
    if dimensions["data_accuracy"] <= 0:
        if passed:
            notes.append("红线策略：数据准确性为 0，强制判为不通过")
        passed = False
        if "数值错误/数据幻觉" not in tags:
            tags.append("数值错误/数据幻觉")

    # 红线 2：超出最大轮次 => 目标达成项 0 分且不通过
    if termination_status == "MAX_TURNS_EXCEEDED":
        if dimensions["goal_completion"] != 0:
            notes.append("红线策略：MAX_TURNS_EXCEEDED，目标达成项归零")
        dimensions["goal_completion"] = 0.0
        total = round(sum(dimensions.values()), 2)
        passed = False
        if "超出最大轮次" not in tags:
            tags.append("超出最大轮次")

    # 红线 3：复读机熔断 => 不通过
    if termination_status == "REPETITION_ABORT":
        passed = False
        if "复读机熔断" not in tags:
            tags.append("复读机熔断")

    # 红线 4：低于通过分数线
    if passed and total < threshold:
        passed = False
        notes.append(f"总分 {total} 低于通过线 {threshold}，判为不通过")

    return passed, total, dimensions, tags, reason, notes


# 裁决输出的最低契约：必须带可审计的数值评分（total_score / dimension_scores 至少一个）。
# D4-05：仅含 pass 的回复虽是「结论」，但没有分数证据——coerce_judgement 会把缺失的
# data_accuracy 当 0 分并打上「数值错误/数据幻觉」红线标签，与 pass=true 自相矛盾；
# 因此把仅 pass 视为格式不合格，交由 chat_json 的纠错重试要求模型补齐分数。
JUDGE_SCORE_KEYS = ("total_score", "dimension_scores")


def _validate_judge_payload(data: dict[str, Any]) -> str | None:
    """校验裁判输出契约：出现任一评分字段即可，否则返回失败原因。"""
    if not any(key in data for key in JUDGE_SCORE_KEYS):
        return (
            "缺少评分字段（total_score / dimension_scores 至少出现一个，仅 pass 不足以构成可审计的裁决）: "
            f"{str(data)[:200]}"
        )
    return None


async def _judge_one(
    model: ModelContext,
    prompt: str,
    *,
    termination_status: str,
    threshold: float,
    temperature: float | None,
) -> JudgeOutcome:
    # 温度优先级：调用方显式覆盖 > 模型配置 temperature > 角色默认值（裁判 0.0）。
    # 传 None 让客户端回退到 ModelContext.temperature，配置页的温度才会真正生效；
    # 模型未配置 temperature 时 effective_temperature 已按 JUDGE 角色回退为 0.0。
    async with LLMClient(model) as client:
        chat = await chat_json(
            client,
            [
                {
                    "role": "system",
                    "content": "你是严格的评分引擎，只能输出合法 JSON，不得输出 Markdown。",
                },
                {"role": "user", "content": prompt},
            ],
            json_mode=True,
            temperature=temperature,
            validator=_validate_judge_payload,
        )
    data = chat.data
    passed, total, dimensions, tags, reason, notes = coerce_judgement(
        data, termination_status=termination_status, threshold=threshold
    )
    if chat.retried:
        notes.append(
            f"裁判输出格式异常（前 {chat.attempts - 1} 次解析/校验失败），"
            f"已通过纠错重试修复（共 {chat.attempts} 次调用）"
        )
    return JudgeOutcome(
        model_id=model.id,
        model_name=f"{model.name}({model.model_name})",
        pass_flag=passed,
        total_score=total,
        dimension_scores=dimensions,
        error_tags=tags,
        reason=reason,
        raw_response=data,
        judge_prompt=prompt,
        prompt_tokens=chat.prompt_tokens,
        completion_tokens=chat.completion_tokens,
        policy_notes=notes,
    )


async def _judge_with_limit(
    model: ModelContext,
    prompt: str,
    *,
    termination_status: str,
    threshold: float,
    temperature: float | None,
) -> JudgeOutcome:
    if int(settings.llm_judge_max_concurrency) <= 0:
        return await _judge_one(
            model,
            prompt,
            termination_status=termination_status,
            threshold=threshold,
            temperature=temperature,
        )
    async with _judge_semaphore():
        return await _judge_one(
            model,
            prompt,
            termination_status=termination_status,
            threshold=threshold,
            temperature=temperature,
        )


async def run_judges(
    *,
    models: list[ModelContext],
    prompt_template: str,
    variables: dict[str, Any],
    strategy: str,
    threshold: float,
    termination_status: str,
    temperature: float | None = None,
) -> tuple[dict[str, Any], list[JudgeOutcome]]:
    """并行调用全部裁判，并按 AVG / VETO 策略聚合。"""
    if not models:
        raise LLMError("未配置可用的裁判模型")
    prompt = render_prompt(prompt_template, variables, strict=False)
    tasks = [
        _judge_with_limit(
            model,
            prompt,
            termination_status=termination_status,
            threshold=threshold,
            temperature=temperature,
        )
        for model in models
    ]
    settled = await asyncio.gather(*tasks, return_exceptions=True)

    outcomes: list[JudgeOutcome] = []
    errors: list[str] = []
    for model, item in zip(models, settled, strict=False):
        if isinstance(item, asyncio.CancelledError):
            raise item
        if isinstance(item, Exception):
            logger.warning("裁判 %s 调用失败: %s", model.name, item)
            errors.append(f"{model.name}: {item}")
        elif isinstance(item, BaseException):
            raise item
        else:
            outcomes.append(item)
    if not outcomes:
        raise LLMError("全部裁判调用失败: " + "; ".join(errors))

    avg_total = round(sum(item.total_score for item in outcomes) / len(outcomes), 2)
    avg_dimensions = {
        name: round(sum(item.dimension_scores.get(name, 0) for item in outcomes) / len(outcomes), 2)
        for name in DIMENSION_MAX
    }
    merged_tags: list[str] = []
    for item in outcomes:
        for tag in item.error_tags:
            if tag not in merged_tags:
                merged_tags.append(tag)

    if strategy == "VETO":
        passed = all(item.pass_flag for item in outcomes)
    elif len(outcomes) == 1:
        # 单裁判时直接尊重裁判自身结论，避免 JudgeResult.pass_flag=False 与聚合 pass=True 矛盾
        passed = outcomes[0].pass_flag
    else:
        passed = avg_total >= threshold and any(item.pass_flag for item in outcomes)

    # P1-08：裁判不完整时的保守裁决
    # - VETO 策略要求全部裁判到场：任一裁判失败即失去否决权，强制 passed=False；
    # - 成功裁判数不足有效多数（< 半数）时标记 incomplete_fatal，由执行器落可重试 ERROR。
    incomplete_fatal = False
    judge_incomplete = bool(errors)
    if errors:
        incomplete_fatal = (
            True if strategy == "VETO" else len(outcomes) < len(models) / 2
        )
        if incomplete_fatal:
            passed = False
        logger.warning(
            "裁判调用不完整 strategy=%s ok=%d failed=%d fatal=%s",
            strategy,
            len(outcomes),
            len(errors),
            incomplete_fatal,
        )

    # 任一裁判命中数据红线则一票否决，避免平均分稀释严重错误
    if any(item.dimension_scores.get("data_accuracy", 0) <= 0 for item in outcomes):
        passed = False
    # 熔断类终止属于硬失败，无论评分策略如何都不允许通过
    if termination_status in {"MAX_TURNS_EXCEEDED", "REPETITION_ABORT"}:
        passed = False

    reason_parts = [
        f"【{item.model_name}】{item.total_score}分：{item.reason}" for item in outcomes
    ]
    if errors:
        reason_parts.append("【调用失败】" + "; ".join(errors))

    policy_notes: list[str] = [note for item in outcomes for note in item.policy_notes]
    if errors:
        policy_notes.insert(
            0,
            f"裁判不完整：{len(errors)} 个裁判调用失败（共配置 {len(models)} 个），"
            + ("已强制判为不通过" if (strategy == "VETO" and not passed) else "结论仅供参考"),
        )
    aspect_results = _aggregate_aspect_results(outcomes)
    first_error_turn = _extract_first_error_turn(outcomes, aspect_results)
    aggregate = {
        "pass": passed,
        "total_score": avg_total,
        "dimension_scores": avg_dimensions,
        "dimension_labels": DIMENSION_LABELS,
        "error_tags": merged_tags,
        "reason": "\n".join(reason_parts),
        "strategy": strategy,
        "threshold": threshold,
        "judge_count": len(outcomes),
        "judge_total": len(models),
        "policy_notes": policy_notes,
        "errors": errors,
        "simulator_tokens": 0,
        "judge_tokens": sum(item.prompt_tokens + item.completion_tokens for item in outcomes),
        "judge_incomplete": judge_incomplete,
        "incomplete_fatal": incomplete_fatal,
        "degraded": judge_incomplete,
    }
    if aspect_results:
        aggregate["aspect_results"] = aspect_results
    if first_error_turn is not None:
        aggregate["first_error_turn"] = first_error_turn
    return aggregate, outcomes


def _aggregate_aspect_results(outcomes: list[JudgeOutcome]) -> dict[str, dict[str, Any]]:
    """聚合多裁判输出的二元维度断言（Binary Aspect-Critics），保守取交集。"""
    merged: dict[str, dict[str, Any]] = {}
    for outcome in outcomes:
        raw = outcome.raw_response if isinstance(outcome.raw_response, dict) else {}
        aspects = raw.get("aspect_results")
        if not isinstance(aspects, dict):
            continue
        for key, item in aspects.items():
            if not isinstance(item, dict):
                continue
            name = str(key).strip()
            if not name:
                continue
            item_passed = bool(item.get("passed", True))
            raw_turn = item.get("turn")
            turn_no: int | None = None
            if raw_turn is not None:
                try:
                    parsed = int(raw_turn)
                    if parsed >= 1:
                        turn_no = parsed
                except (TypeError, ValueError):
                    turn_no = None
            reason = str(item.get("reason") or "").strip()
            prev = merged.get(name)
            if prev is None:
                merged[name] = {
                    "passed": item_passed,
                    "turn": turn_no if not item_passed else None,
                    "reason": reason,
                }
            else:
                prev["passed"] = bool(prev["passed"]) and item_passed
                if (
                    not item_passed
                    and turn_no is not None
                    and (prev["turn"] is None or turn_no < prev["turn"])
                ):
                    prev["turn"] = turn_no
                if reason and reason not in str(prev.get("reason") or ""):
                    prev["reason"] = f"{prev['reason']}；{reason}".strip("；")
    return merged


def _extract_first_error_turn(
    outcomes: list[JudgeOutcome],
    aspect_results: dict[str, dict[str, Any]],
) -> int | None:
    candidates: list[int] = []
    for outcome in outcomes:
        raw = outcome.raw_response if isinstance(outcome.raw_response, dict) else {}
        raw_turn = raw.get("first_error_turn")
        if raw_turn is not None:
            try:
                parsed = int(raw_turn)
                if parsed >= 1:
                    candidates.append(parsed)
            except (TypeError, ValueError):
                pass
    for item in aspect_results.values():
        if not item.get("passed") and item.get("turn") is not None:
            try:
                parsed = int(item["turn"])
                if parsed >= 1:
                    candidates.append(parsed)
            except (TypeError, ValueError):
                pass
    return min(candidates) if candidates else None


def _turn_rule_passed(record: dict[str, Any]) -> bool:
    rule_check = record.get("rule_check")
    if not isinstance(rule_check, dict) or not rule_check:
        return True
    passed = rule_check.get("passed")
    if isinstance(passed, bool):
        return passed
    checks = rule_check.get("checks") or []
    return all(
        bool(item.get("passed"))
        for item in checks
        if isinstance(item, dict)
    )


async def run_static_multi_turn_judges(
    *,
    models: list[ModelContext],
    prompt_template: str,
    snapshot: dict[str, Any],
    turn_records: list[dict[str, Any]],
    termination_status: str,
    strategy: str,
    threshold: float,
    temperature: float | None = None,
    env_variables: dict[str, Any] | None = None,
    fail_fast_aborted: bool = False,
    advisory_only: bool = False,
) -> tuple[dict[str, Any], list[TurnGradeOutcome], list[JudgeOutcome]]:
    """静态多轮逐轮并发裁决并聚合整通结果。

    每轮通过 ``run_judges`` 复用内置/自定义 LLM_JUDGE 模板、单/多裁判
    ``AVG`` / ``VETO`` 与 P1-08 不完整保守策略；其内部 ``_judge_semaphore``
    负责进程级并发限流。
    """
    if not models and not advisory_only:
        raise LLMError("未配置可用的裁判模型")
    indexed_records = [
        (_turn_record_index(item, position), position, item)
        for position, item in enumerate(turn_records, start=1)
    ]
    indexed_records.sort(key=lambda row: (row[0], row[1]))

    async def _judge_turn(turn_index: int, record: dict[str, Any]) -> TurnGradeOutcome:
        variables = build_turn_judge_variables(
            snapshot,
            turn_records,
            turn_index,
            termination_status,
            env_variables=env_variables,
        )
        rule_passed = _turn_rule_passed(record)
        try:
            aggregate, outcomes = await run_judges(
                models=models,
                prompt_template=prompt_template,
                variables=variables,
                strategy=strategy,
                threshold=threshold,
                termination_status=termination_status,
                temperature=temperature,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            message = f"{type(exc).__name__}: {exc}"
            logger.warning(
                "静态多轮第 %s 轮裁判调用失败: %s", turn_index, message
            )
            return TurnGradeOutcome(
                turn_index=turn_index,
                pass_flag=None if advisory_only else False,
                judge_passed=False,
                rule_passed=rule_passed,
                # 该轮所有裁判均不可用：不得伪造 0 分，标记为缺失（None）
                total_score=None,
                dimension_scores=None,
                error_tags=None,
                reason="",
                policy_notes=[
                    (
                        f"质量分裁判不可用（共配置 {len(models)} 个），该轮不产生质量分"
                        if advisory_only
                        else f"裁判调用失败（共配置 {len(models)} 个），该轮裁决不可信"
                    )
                ],
                errors=[message],
                judge_tokens=0,
                judge_count=0,
                judge_total=len(models),
                judge_incomplete=True,
                incomplete_fatal=True,
                all_judges_agree=None,
                outcomes=[],
            )
        for outcome in outcomes:
            outcome.turn_index = turn_index
        judge_passed = bool(aggregate.get("pass"))
        incomplete_fatal = bool(aggregate.get("incomplete_fatal"))
        if advisory_only:
            pass_flag: bool | None = None
        else:
            pass_flag = judge_passed and rule_passed and not incomplete_fatal
        if len(models) > 1:
            all_agree: bool | None = (
                len(outcomes) == len(models)
                and len({item.pass_flag for item in outcomes}) == 1
            )
        else:
            all_agree = None
        return TurnGradeOutcome(
            turn_index=turn_index,
            pass_flag=pass_flag,
            judge_passed=judge_passed,
            rule_passed=rule_passed,
            total_score=float(aggregate.get("total_score") or 0.0),
            dimension_scores={
                name: float((aggregate.get("dimension_scores") or {}).get(name, 0.0))
                for name in DIMENSION_MAX
            },
            error_tags=list(aggregate.get("error_tags") or []),
            reason=str(aggregate.get("reason") or ""),
            policy_notes=list(aggregate.get("policy_notes") or []),
            errors=list(aggregate.get("errors") or []),
            judge_tokens=int(aggregate.get("judge_tokens") or 0),
            judge_count=int(aggregate.get("judge_count") or len(outcomes)),
            judge_total=int(aggregate.get("judge_total") or len(models)),
            judge_incomplete=bool(aggregate.get("judge_incomplete")),
            incomplete_fatal=incomplete_fatal,
            all_judges_agree=all_agree,
            outcomes=list(outcomes),
        )

    if indexed_records:
        results = await asyncio.gather(
            *(
                _judge_turn(turn_index, record)
                for turn_index, _position, record in indexed_records
            ),
            return_exceptions=True,
        )
        turn_grades: list[TurnGradeOutcome] = []
        for item in results:
            if isinstance(item, asyncio.CancelledError):
                raise item
            if isinstance(item, BaseException):
                raise item
            turn_grades.append(item)
    else:
        turn_grades = []
    turn_grades.sort(key=lambda grade: grade.turn_index)
    outcomes: list[JudgeOutcome] = [
        outcome for grade in turn_grades for outcome in grade.outcomes
    ]

    scored_grades = [grade for grade in turn_grades if grade.total_score is not None]
    if scored_grades:
        total_score = round(
            sum(float(grade.total_score) for grade in scored_grades) / len(scored_grades), 2
        )
        dimension_scores = {
            name: round(
                sum(
                    float((grade.dimension_scores or {}).get(name, 0.0))
                    for grade in scored_grades
                )
                / len(scored_grades),
                2,
            )
            for name in DIMENSION_MAX
        }
    else:
        total_score = None
        dimension_scores = None

    merged_tags: list[str] = []
    for grade in turn_grades:
        for tag in grade.error_tags or []:
            if tag not in merged_tags:
                merged_tags.append(tag)
    policy_notes: list[str] = []
    errors: list[str] = []
    notes: list[str] = []
    for grade in turn_grades:
        for note in grade.policy_notes:
            text = f"T{grade.turn_index}：{note}"
            if text not in policy_notes:
                policy_notes.append(text)
        for error in grade.errors:
            text = f"T{grade.turn_index}：{error}"
            if text not in errors:
                errors.append(text)
        if grade.total_score is None:
            notes.append(
                f"T{grade.turn_index}：质量分裁判不可用（裁判调用失败），该轮不参与质量分均值"
            )
    if turn_grades and not scored_grades:
        notes.insert(0, "质量分裁判不可用：全部轮次裁判调用失败，未产生质量分与四维得分")
    if fail_fast_aborted:
        policy_notes.append("因 fail_fast 提前中断，仅评判已执行轮次，整通判为不通过")

    incomplete_fatal = any(grade.incomplete_fatal for grade in turn_grades)
    judge_incomplete = any(grade.judge_incomplete for grade in turn_grades)
    passed = (
        bool(turn_grades)
        and all(grade.pass_flag is True for grade in turn_grades)
        and not incomplete_fatal
        and not fail_fast_aborted
    )
    reason_parts = []
    for grade in turn_grades:
        label = (
            "通过"
            if grade.pass_flag is True
            or (grade.pass_flag is None and grade.judge_passed)
            else "未通过"
        )
        score_text = (
            f"{grade.total_score}分"
            if grade.total_score is not None
            else "质量分不可用"
        )
        reason_parts.append(
            f"[T{grade.turn_index} · {score_text} · {label}] {grade.reason}"
        )
    if errors:
        reason_parts.append("【调用失败】" + "; ".join(errors))
    failed_turns = [
        grade.turn_index for grade in turn_grades if grade.incomplete_fatal
    ]
    aggregate = {
        "pass": passed,
        "total_score": total_score,
        "dimension_scores": dimension_scores,
        "dimension_labels": DIMENSION_LABELS,
        "error_tags": merged_tags,
        "reason": "\n".join(reason_parts),
        "strategy": strategy,
        "threshold": threshold,
        "scoring_scope": "PER_TURN",
        "turn_count": len(turn_grades),
        "turn_pass_count": sum(
            1 for grade in turn_grades if grade.pass_flag is True
        ),
        "turn_scores": [grade.total_score for grade in turn_grades],
        "turn_judge_tokens": [grade.judge_tokens for grade in turn_grades],
        "judge_count": len(models),
        "judge_total": len(models),
        "successful_judge_count": sum(grade.judge_count for grade in turn_grades),
        "successful_turn_count": sum(
            1
            for grade in turn_grades
            if grade.judge_count > 0 and not grade.incomplete_fatal
        ),
        "failed_turns": failed_turns,
        "agreement": (
            sum(1 for grade in turn_grades if grade.all_judges_agree is True)
            if len(models) > 1
            else None
        ),
        "policy_notes": policy_notes,
        "errors": errors,
        "notes": notes,
        "simulator_tokens": 0,
        "judge_tokens": sum(grade.judge_tokens for grade in turn_grades),
        "judge_incomplete": judge_incomplete,
        "incomplete_fatal": incomplete_fatal,
        "degraded": judge_incomplete,
        "advisory_only": advisory_only,
    }
    aspect_results = _aggregate_aspect_results(outcomes)
    if aspect_results:
        aggregate["aspect_results"] = aspect_results
    failed_grade_turns = [
        grade.turn_index for grade in turn_grades if grade.pass_flag is False
    ]
    extracted_first = _extract_first_error_turn(outcomes, aspect_results)
    candidates = [t for t in (*failed_grade_turns, extracted_first) if t is not None]
    if candidates:
        aggregate["first_error_turn"] = min(candidates)
    return aggregate, turn_grades, outcomes


def default_threshold() -> float:
    return settings.pass_threshold
