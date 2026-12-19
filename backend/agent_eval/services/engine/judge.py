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
        }


def build_expected_text(snapshot: dict[str, Any]) -> str:
    """根据用例类型拼装喂给裁判的预期口径。"""
    case_type = snapshot.get("case_type")
    parts: list[str] = []
    if snapshot.get("user_goal"):
        parts.append(f"【测试目标】{snapshot['user_goal']}")
    if snapshot.get("expected_answer"):
        parts.append(f"【预期口径】{snapshot['expected_answer']}")
    if case_type == "STATIC_MULTI":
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
    return aggregate, outcomes


def default_threshold() -> float:
    return settings.pass_threshold
