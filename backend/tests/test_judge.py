"""混合裁决：分数规整、红线策略与多裁判聚合单元测试。"""

from __future__ import annotations

import asyncio
import contextlib
from types import SimpleNamespace
from typing import Any, Self

import pytest

from agent_eval.services.engine.judge import (
    DIMENSION_MAX,
    JudgeOutcome,
    _judge_one,
    build_judge_variables,
    coerce_judgement,
    run_judges,
)
from agent_eval.services.llm.client import LLMError


def _data(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "pass": True,
        "total_score": 92,
        "dimension_scores": {
            "data_accuracy": 40,
            "logic_consistency": 28,
            "goal_completion": 16,
            "tone_clarity": 8,
        },
        "error_tags": [],
        "reason": "金额与底层取数一致",
    }
    base.update(overrides)
    return base


def test_build_judge_variables_merges_environment_context() -> None:
    """裁判变量上下文必须合并环境变量池（全局配置），用例请求变量同名优先。"""
    import json

    variables = build_judge_variables(
        {
            "case_type": "SINGLE",
            "name": "环境变量上下文",
            "request_variables": {"region": "case-region", "phone": "13800138000"},
        },
        [{"turn_index": 1, "query": "查账单", "final_answer": "已查询"}],
        "COMPLETED",
        env_variables={
            "region": "env-region",
            "judge_rule": "严格按口径核对金额",
        },
    )
    merged = json.loads(variables["request_variables"])
    assert merged["region"] == "case-region"
    assert merged["phone"] == "13800138000"
    assert merged["judge_rule"] == "严格按口径核对金额"
    assert variables["judge_rule"] == "严格按口径核对金额"
    assert variables["region"] == "case-region"


def test_normal_judgement() -> None:
    passed, total, dims, tags, reason, notes = coerce_judgement(
        _data(), termination_status="GOAL_ACHIEVED", threshold=60
    )
    assert passed is True
    assert total == 92
    assert dims == {"data_accuracy": 40, "logic_consistency": 28, "goal_completion": 16, "tone_clarity": 8}
    assert tags == []
    assert reason and notes == []


def test_data_accuracy_red_line() -> None:
    data = _data(
        **{"pass": True},
        total_score=70,
        dimension_scores={
            "data_accuracy": 0,
            "logic_consistency": 30,
            "goal_completion": 30,
            "tone_clarity": 10,
        },
    )
    passed, total, dims, tags, _, notes = coerce_judgement(
        data, termination_status="COMPLETED", threshold=60
    )
    assert passed is False
    assert dims["data_accuracy"] == 0
    assert "数值错误/数据幻觉" in tags
    assert any("红线" in note for note in notes)


def test_max_turns_red_line_zeroes_goal() -> None:
    passed, total, dims, tags, _, notes = coerce_judgement(
        _data(total_score=80), termination_status="MAX_TURNS_EXCEEDED", threshold=60
    )
    assert passed is False
    assert dims["goal_completion"] == 0
    assert total == round(sum(dims.values()), 2)
    assert "超出最大轮次" in tags
    assert any("MAX_TURNS_EXCEEDED" in note for note in notes)


def test_repetition_abort_red_line() -> None:
    passed, _, _, tags, _, _ = coerce_judgement(
        _data(), termination_status="REPETITION_ABORT", threshold=60
    )
    assert passed is False
    assert "复读机熔断" in tags


def test_below_threshold_fails() -> None:
    passed, total, _, _, _, notes = coerce_judgement(
        _data(
            **{"pass": True},
            total_score=55,
            dimension_scores={
                "data_accuracy": 20,
                "logic_consistency": 15,
                "goal_completion": 12,
                "tone_clarity": 8,
            },
        ),
        termination_status="COMPLETED",
        threshold=60,
    )
    assert passed is False
    assert total == 55
    assert any("低于通过线" in note for note in notes)


def test_total_score_corrected_by_dimensions() -> None:
    data = _data(
        total_score=10,
        dimension_scores={
            "data_accuracy": 40,
            "logic_consistency": 30,
            "goal_completion": 20,
            "tone_clarity": 10,
        },
    )
    passed, total, _, _, _, notes = coerce_judgement(
        data, termination_status="COMPLETED", threshold=60
    )
    assert passed is True
    assert total == 100
    assert any("校正" in note for note in notes)


def test_dimensions_scaled_when_missing() -> None:
    data = _data(total_score=50, dimension_scores={})
    passed, total, dims, _, _, notes = coerce_judgement(
        data, termination_status="COMPLETED", threshold=60
    )
    assert passed is False
    assert total == 50
    assert dims == {name: round(maximum * 0.5, 2) for name, maximum in DIMENSION_MAX.items()}
    assert any("折算" in note for note in notes)


def _outcome(score: float, passed: bool, data_accuracy: float = 40) -> JudgeOutcome:
    return JudgeOutcome(
        model_id=1,
        model_name="judge-1",
        pass_flag=passed,
        total_score=score,
        dimension_scores={
            "data_accuracy": data_accuracy,
            "logic_consistency": 25,
            "goal_completion": 15,
            "tone_clarity": 8,
        },
        error_tags=[],
        reason="ok",
        raw_response={},
        judge_prompt="p",
    )


def test_judge_one_tolerates_partial_json(monkeypatch: Any) -> None:
    """OpenCode 裁判只返回 pass/total_score 时按总分折算，不应整单报错。"""

    class FakeClient:
        def __init__(self, model: Any) -> None:
            self.model = model

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *exc_info: object) -> None:
            return None

        async def chat(self, *args: Any, **kwargs: Any) -> Any:
            return SimpleNamespace(
                content='{"pass": true, "total_score": 91, "reason": "取数一致"}',
                prompt_tokens=123,
                completion_tokens=45,
            )

    monkeypatch.setattr("agent_eval.services.engine.judge.LLMClient", FakeClient)
    model = SimpleNamespace(id=7, name="OpenCode 裁判", model_name="mock/judge-a")
    outcome = asyncio.run(
        _judge_one(
            model,  # type: ignore[arg-type]
            "评分",
            termination_status="COMPLETED",
            threshold=60,
            temperature=None,
        )
    )
    assert outcome.pass_flag is True
    assert outcome.total_score == 91
    assert outcome.dimension_scores["data_accuracy"] > 0
    assert outcome.prompt_tokens == 123
    assert outcome.completion_tokens == 45


def test_judge_one_rejects_non_scoring_json(monkeypatch: Any) -> None:
    from agent_eval.core.config import settings as app_settings

    monkeypatch.setattr(app_settings, "llm_json_retry_backoff_seconds", 0.0)

    class FakeClient:
        def __init__(self, model: Any) -> None:
            self.model = model

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *exc_info: object) -> None:
            return None

        async def chat(self, *args: Any, **kwargs: Any) -> Any:
            return SimpleNamespace(
                content='{"note": "看不懂"}', prompt_tokens=1, completion_tokens=1
            )

    monkeypatch.setattr("agent_eval.services.engine.judge.LLMClient", FakeClient)
    model = SimpleNamespace(id=8, name="坏裁判", model_name="bad")
    with pytest.raises(LLMError):
        asyncio.run(
            _judge_one(
                model,  # type: ignore[arg-type]
                "评分",
                termination_status="COMPLETED",
                threshold=60,
                temperature=None,
            )
        )


def test_judge_one_recovers_after_format_retry(monkeypatch: Any) -> None:
    """模型输出不稳定（先坏后好）时，裁决应通过纠错重试自愈而不是报错。"""
    from agent_eval.core.config import settings as app_settings

    monkeypatch.setattr(app_settings, "llm_json_retry_backoff_seconds", 0.0)

    class FakeClient:
        def __init__(self, model: Any) -> None:
            self.model = model

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *exc_info: object) -> None:
            return None

        async def chat(self, messages: Any, **kwargs: Any) -> Any:
            if len(messages) == 2:  # 首次调用：system + user 原始对话
                return SimpleNamespace(
                    content="综合来看该回答数据准确，我认为可以通过。",
                    prompt_tokens=100,
                    completion_tokens=50,
                )
            return SimpleNamespace(
                content='{"pass": true, "total_score": 91, "reason": "取数一致"}',
                prompt_tokens=120,
                completion_tokens=60,
            )

    monkeypatch.setattr("agent_eval.services.engine.judge.LLMClient", FakeClient)
    model = SimpleNamespace(id=9, name="不稳定裁判", model_name="mock/judge-b")
    outcome = asyncio.run(
        _judge_one(
            model,  # type: ignore[arg-type]
            "评分",
            termination_status="COMPLETED",
            threshold=60,
            temperature=None,
        )
    )
    assert outcome.pass_flag is True
    assert outcome.total_score == 91
    # 重试产生的过程说明进入 policy_notes，token 按全部尝试累计
    assert any("重试" in note for note in outcome.policy_notes)
    assert outcome.prompt_tokens == 220
    assert outcome.completion_tokens == 110


def test_judge_one_uses_configured_temperature_by_default(monkeypatch: Any) -> None:
    """不显式传温度时应透传 None，让客户端回退到模型配置（未配置即 0.0）。"""
    captured: list[float | None] = []

    class FakeClient:
        def __init__(self, model: Any) -> None:
            self.model = model

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *exc_info: object) -> None:
            return None

        async def chat(self, *args: Any, **kwargs: Any) -> Any:
            captured.append(kwargs.get("temperature"))
            return SimpleNamespace(
                content='{"pass": true, "total_score": 88}',
                prompt_tokens=1,
                completion_tokens=1,
            )

    monkeypatch.setattr("agent_eval.services.engine.judge.LLMClient", FakeClient)
    model = SimpleNamespace(id=10, name="裁判", model_name="mock/judge-c")

    asyncio.run(
        _judge_one(
            model,  # type: ignore[arg-type]
            "评分",
            termination_status="COMPLETED",
            threshold=60,
            temperature=None,
        )
    )
    assert captured == [None]

    asyncio.run(
        _judge_one(
            model,  # type: ignore[arg-type]
            "评分",
            termination_status="COMPLETED",
            threshold=60,
            temperature=0.35,
        )
    )
    assert captured[-1] == 0.35


def test_run_judges_avg_strategy(monkeypatch: Any) -> None:
    async def fake_judge_one(model: Any, prompt: str, **kwargs: Any) -> JudgeOutcome:
        score = 90 if model.name == "A" else 70
        return _outcome(score, True)

    monkeypatch.setattr("agent_eval.services.engine.judge._judge_one", fake_judge_one)
    models = [
        SimpleNamespace(id=1, name="A", model_name="m1"),
        SimpleNamespace(id=2, name="B", model_name="m2"),
    ]
    aggregate, outcomes = asyncio.run(
        run_judges(
            models=models,  # type: ignore[arg-type]
            prompt_template="评分 {{case_type}}",
            variables={"case_type": "SINGLE"},
            strategy="AVG",
            threshold=60,
            termination_status="COMPLETED",
        )
    )
    assert len(outcomes) == 2
    assert aggregate["total_score"] == 80
    assert aggregate["pass"] is True
    assert aggregate["judge_count"] == 2


# ---------------------------------------------------------------------- #
# WP-04 / P1-08：多裁判部分失败时不得静默按成功子集聚合
# ---------------------------------------------------------------------- #
def _run_judges_with_failures(monkeypatch: Any, failures: set[str], strategy: str) -> dict[str, Any]:
    async def fake_judge_one(model: Any, prompt: str, **kwargs: Any) -> JudgeOutcome:
        if model.name in failures:
            raise LLMError(f"{model.name} down")
        return _outcome(90, True)

    monkeypatch.setattr("agent_eval.services.engine.judge._judge_one", fake_judge_one)
    models = [
        SimpleNamespace(id=1, name="A", model_name="m1"),
        SimpleNamespace(id=2, name="B", model_name="m2"),
        SimpleNamespace(id=3, name="C", model_name="m3"),
    ]
    aggregate, outcomes = asyncio.run(
        run_judges(
            models=models,  # type: ignore[arg-type]
            prompt_template="评分 {{case_type}}",
            variables={"case_type": "SINGLE"},
            strategy=strategy,
            threshold=60,
            termination_status="COMPLETED",
        )
    )
    aggregate["_outcomes"] = outcomes
    return aggregate


def test_veto_with_partial_failures_forces_fail_and_marks_incomplete(monkeypatch: Any) -> None:
    """2 裁判 VETO：1 PASS + 1 LLMError → passed=False、incomplete_fatal=True、degraded=True。"""
    async def fake_judge_one(model: Any, prompt: str, **kwargs: Any) -> JudgeOutcome:
        if model.name == "B":
            raise LLMError("B down")
        return _outcome(90, True)

    monkeypatch.setattr("agent_eval.services.engine.judge._judge_one", fake_judge_one)
    models = [
        SimpleNamespace(id=1, name="A", model_name="m1"),
        SimpleNamespace(id=2, name="B", model_name="m2"),
    ]
    aggregate, outcomes = asyncio.run(
        run_judges(
            models=models,  # type: ignore[arg-type]
            prompt_template="评分",
            variables={},
            strategy="VETO",
            threshold=60,
            termination_status="COMPLETED",
        )
    )
    assert len(outcomes) == 1
    assert aggregate["pass"] is False
    assert aggregate["incomplete_fatal"] is True
    assert aggregate["judge_incomplete"] is True
    assert aggregate["degraded"] is True
    assert aggregate["judge_count"] == 1
    assert aggregate["judge_total"] == 2
    assert aggregate["policy_notes"][0].startswith("裁判不完整：1 个裁判调用失败")
    assert any("调用失败" in part for part in aggregate["reason"].split("\n"))


def test_majority_below_half_is_incomplete_fatal(monkeypatch: Any) -> None:
    """3 裁判：1 PASS + 2 LLMError → 成功数不足半数 → incomplete_fatal=True，passed=False。"""
    aggregate = _run_judges_with_failures(monkeypatch, {"B", "C"}, "AVG")
    assert aggregate["judge_count"] == 1
    assert aggregate["incomplete_fatal"] is True
    assert aggregate["pass"] is False


def test_majority_at_or_above_half_is_degraded_but_not_fatal(monkeypatch: Any) -> None:
    """3 裁判：2 PASS + 1 LLMError → 结论降级标记但仍可按多数意见判定。"""
    aggregate = _run_judges_with_failures(monkeypatch, {"C"}, "AVG")
    assert aggregate["judge_count"] == 2
    assert aggregate["incomplete_fatal"] is False
    assert aggregate["judge_incomplete"] is True
    assert aggregate["pass"] is True


def test_all_judge_failures_still_raise(monkeypatch: Any) -> None:
    aggregate = None
    with contextlib.suppress(LLMError):
        aggregate = _run_judges_with_failures(monkeypatch, {"A", "B", "C"}, "AVG")
    assert aggregate is None
