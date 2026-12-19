"""静态多轮逐轮打分：逐轮期望/前缀隔离、规则合并、并发裁决聚合与执行器端到端测试。"""

from __future__ import annotations

import copy
import json
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy import delete, select, text

from agent_eval.api.v1 import tasks as tasks_api
from agent_eval.core.context import current_secret_values_var
from agent_eval.db.session import SessionLocal
from agent_eval.main import app
from agent_eval.mcp.formatter import compact_trace
from agent_eval.models.execution import ExecutionRecord, JudgeResult, TurnTrace
from agent_eval.models.gold_query import FactResult
from agent_eval.models.test_case import TestCase as CaseModel
from agent_eval.models.test_case import TestCaseRevision as CaseRevisionModel
from agent_eval.services.engine import judge as judge_module
from agent_eval.services.engine.executor import CaseExecutor, _redact_turn_grade
from agent_eval.services.engine.judge import (
    JudgeOutcome,
    TurnGradeOutcome,
    _match_static_turn,
    build_expected_text,
    build_turn_expected_text,
    build_turn_judge_variables,
    run_static_multi_turn_judges,
)
from agent_eval.services.engine.rule_evaluator import (
    RuleCheck,
    RuleResult,
    evaluate_rules,
    merge_rule_results,
)
from agent_eval.services.engine.self_check import format_judge_reasons
from agent_eval.services.llm.client import LLMError

DIM_MAX = {
    "data_accuracy": 40,
    "logic_consistency": 30,
    "goal_completion": 20,
    "tone_clarity": 10,
}


def _dims(total: float, data_accuracy: float | None = None) -> dict[str, float]:
    if data_accuracy is not None:
        remaining = max(0.0, total - data_accuracy)
        return {
            "data_accuracy": data_accuracy,
            "logic_consistency": round(min(30.0, remaining * 0.55), 2),
            "goal_completion": round(min(20.0, remaining * 0.3), 2),
            "tone_clarity": round(min(10.0, remaining * 0.15), 2),
        }
    scale = total / 100.0
    return {name: round(maximum * scale, 2) for name, maximum in DIM_MAX.items()}


def _outcome(
    model: Any,
    *,
    score: float,
    passed: bool,
    reason: str = "ok",
    data_accuracy: float | None = None,
    error_tags: list[str] | None = None,
    turn_index: int | None = None,
) -> JudgeOutcome:
    return JudgeOutcome(
        model_id=getattr(model, "id", 1),
        model_name=getattr(model, "name", "judge"),
        pass_flag=passed,
        total_score=score,
        dimension_scores=_dims(score, data_accuracy),
        error_tags=list(error_tags or []),
        reason=reason,
        raw_response={},
        judge_prompt="prompt",
        turn_index=turn_index,
    )


def _snapshot_static() -> dict[str, Any]:
    return {
        "case_type": "STATIC_MULTI",
        "name": "静态多轮",
        "code": "STATIC-TEST",
        "user_goal": "核对两轮账单目标",
        "turns": [
            {
                "index": 1,
                "query": "查账单总额",
                "expected_answer": "第一轮应回答 268.5",
                "expected_rules": {"must_contain": ["268.5"]},
                "notes": "第一轮备注",
            },
            {
                "index": 2,
                "query": "查超套费",
                "expected_answer": "第二轮应回答 27",
                "expected_rules": {"must_contain": ["27"]},
                "notes": "第二轮备注",
            },
        ],
        "session_expected": {
            "expected_answer": "最终会话预期：268.5 与 27",
            "expected_rules": {"must_contain": ["超套"]},
        },
    }


def _records() -> list[dict[str, Any]]:
    return [
        {
            "turn_index": 1,
            "query": "查账单总额",
            "final_answer": "账单总额 268.5 元",
            "raw_db_data": {"bill_total": 268.5},
            "rule_check": {"passed": True, "checks": [{"passed": True}]},
        },
        {
            "turn_index": 2,
            "query": "查超套费",
            "final_answer": "超套费 27 元",
            "raw_db_data": {"overage_fee": 27},
            "rule_check": {"passed": True, "checks": [{"passed": True}]},
        },
    ]


# --------------------------------------------------------------------------- #
# 预期口径与变量构造
# --------------------------------------------------------------------------- #
def test_build_expected_text_includes_static_turn_expectations() -> None:
    text = build_expected_text(_snapshot_static())
    assert "第一轮应回答 268.5" in text
    assert "第二轮应回答 27" in text
    assert "第一轮备注" in text
    assert "第二轮备注" in text
    assert "【第 1 轮规则】" in text
    assert "会话级预期" in text


def test_match_static_turn_by_index_and_position_fallback() -> None:
    snapshot = {
        "turns": [
            {"index": 2, "query": "b"},
            {"index": 1, "query": "a"},
            {"query": "fallback-3"},
        ]
    }
    assert _match_static_turn(snapshot, 1) == {"index": 1, "query": "a"}
    assert _match_static_turn(snapshot, 2) == {"index": 2, "query": "b"}
    assert _match_static_turn(snapshot, 3) == {"query": "fallback-3"}
    assert _match_static_turn(snapshot, 4) is None
    assert _match_static_turn({"turns": [{"query": "pos-1"}]}, 1) == {"query": "pos-1"}


def test_build_turn_expected_text_middle_reference_last_mandatory() -> None:
    snapshot = _snapshot_static()
    middle = build_turn_expected_text(
        snapshot, 1, total_turns=2, is_last_turn=False
    )
    last = build_turn_expected_text(
        snapshot, 2, total_turns=2, is_last_turn=True
    )
    assert "第 1 / 2 轮" in middle
    assert "第一轮应回答 268.5" in middle
    assert "第二轮应回答 27" not in middle
    assert "背景参考" in middle
    assert "必检" not in middle
    assert "会话级最终预期（必检）" not in middle
    assert "第 2 / 2 轮" in last
    assert "第二轮应回答 27" in last
    assert "会话级最终预期（必检）" in last
    assert "最终会话预期：268.5 与 27" in last


def test_build_turn_judge_variables_prefix_isolation_and_redaction() -> None:
    secret = "SECRET-TOKEN-XYZ-123"
    token = current_secret_values_var.set(frozenset({secret}))
    try:
        snapshot = {
            **_snapshot_static(),
            "turns": [
                {
                    "index": 1,
                    "query": "第一轮问题",
                    "expected_answer": "T1_EXPECTED",
                },
                {
                    "index": 2,
                    "query": "第二轮问题",
                    "expected_answer": "T2_EXPECTED",
                },
                {
                    "index": 3,
                    "query": "第三轮问题",
                    "expected_answer": "FUTURE_TURN3_LEAK",
                },
            ],
            "request_variables": {"token": f"Bearer {secret}"},
        }
        records = [
            {
                "turn_index": 1,
                "query": f"第一轮问题 {secret}",
                "final_answer": f"第一轮回答 {secret}",
                "raw_db_data": {"secret": secret, "round": 1},
                "rule_check": None,
            },
            {
                "turn_index": 2,
                "query": f"第二轮问题 {secret}",
                "final_answer": f"第二轮回答 {secret}",
                "raw_db_data": {"secret": secret, "round": 2},
                "rule_check": None,
            },
            {
                "turn_index": 3,
                "query": "FUTURE_TURN3_LEAK_QUERY",
                "final_answer": "FUTURE_TURN3_LEAK_ANSWER",
                "raw_db_data": {"leak": "FUTURE_TURN3_LEAK_DB"},
                "rule_check": None,
            },
        ]
        variables = build_turn_judge_variables(
            snapshot,
            records,
            2,
            "COMPLETED",
            env_variables={"env_token": f"ENV-{secret}"},
        )
    finally:
        current_secret_values_var.reset(token)

    assert variables["current_turn"] == 2
    assert variables["current_query"] == "第二轮问题 ***REDACTED***"
    assert variables["final_answer"] == "第二轮回答 ***REDACTED***"
    assert "第一轮问题" in variables["chat_history"]
    assert "第二轮问题" in variables["chat_history"]
    assert "第三轮问题" not in variables["chat_history"]
    assert "FUTURE_TURN3_LEAK" not in variables["expected_answer"]
    assert "T2_EXPECTED" in variables["expected_answer"]
    assert "背景参考" in variables["expected_answer"]
    assert "FUTURE_TURN3_LEAK" not in variables["raw_db_data"]
    assert '"round": 1' in variables["raw_db_data"]
    assert '"round": 2' in variables["raw_db_data"]
    assert '"round": 3' not in variables["raw_db_data"]
    # P1-04：静态模板凭据 / 运行期 Token 全部脱敏，不出现在任何变量值中
    dumped = json.dumps(variables, ensure_ascii=False, default=str)
    assert secret not in dumped
    assert "***REDACTED***" in dumped
    assert "env_token" in variables


# --------------------------------------------------------------------------- #
# 规则合并
# --------------------------------------------------------------------------- #
def test_merge_rule_results_with_session_rules() -> None:
    turn1 = evaluate_rules(
        "账单总额 268.5 元", {"amounts": [{"label": "账单总额", "value": 268.5}]}
    )
    turn2 = evaluate_rules(
        "超套费 27 元", {"amounts": [{"label": "超套费", "value": 27.0}]}
    )
    session = evaluate_rules("268.5 和 27 超套", {"must_contain": ["超套"]})
    merged = merge_rule_results([turn1, turn2], session_result=session)
    labels = [check.label for check in merged.checks]
    assert "T1 · 账单总额" in labels
    assert "T2 · 超套费" in labels
    assert "会话级 · 必须包含「超套」" in labels
    assert merged.passed is True

    failing_session = RuleResult(
        passed=False,
        checks=[
            RuleCheck(
                type="must_contain",
                label="必须包含「超套」",
                expected="超套",
                actual=None,
                passed=False,
            )
        ],
        extracted={"amounts": ["268.5"]},
    )
    failed = merge_rule_results([turn1], session_result=failing_session)
    assert failed.passed is False
    assert failed.checks[-1].label == "会话级 · 必须包含「超套」"
    assert "268.5" in failed.extracted["amounts"]


# --------------------------------------------------------------------------- #
# 逐轮裁决聚合
# --------------------------------------------------------------------------- #
def _models(count: int = 1) -> list[Any]:
    names = ["A", "B", "C"]
    return [
        SimpleNamespace(id=index + 1, name=names[index], model_name=f"m{index + 1}")
        for index in range(count)
    ]


async def test_run_static_multi_turn_judges_all_pass_means(monkeypatch: Any) -> None:
    async def fake_run_judges(**kwargs: Any) -> tuple[dict[str, Any], list[JudgeOutcome]]:
        turn = int(kwargs["variables"]["current_turn"])
        score = 90.0 if turn == 1 else 80.0
        outcome = _outcome(_models(1)[0], score=score, passed=True, reason=f"turn-{turn}")
        return (
            {
                "pass": True,
                "total_score": score,
                "dimension_scores": _dims(score),
                "error_tags": [],
                "reason": f"turn-{turn} reason",
                "judge_count": 1,
                "judge_total": 1,
                "policy_notes": [],
                "errors": [],
                "judge_tokens": 10 * turn,
                "judge_incomplete": False,
                "incomplete_fatal": False,
            },
            [outcome],
        )

    monkeypatch.setattr(judge_module, "run_judges", fake_run_judges)
    aggregate, grades, outcomes = await run_static_multi_turn_judges(
        models=_models(1),
        prompt_template="评分",
        snapshot=_snapshot_static(),
        turn_records=_records(),
        termination_status="COMPLETED",
        strategy="AVG",
        threshold=60,
    )
    assert aggregate["scoring_scope"] == "PER_TURN"
    assert aggregate["pass"] is True
    assert aggregate["total_score"] == 85.0
    assert aggregate["dimension_scores"] == {
        name: round((_dims(90)[name] + _dims(80)[name]) / 2, 2) for name in DIM_MAX
    }
    assert aggregate["turn_count"] == 2
    assert aggregate["turn_pass_count"] == 2
    assert aggregate["turn_scores"] == [90.0, 80.0]
    assert aggregate["judge_count"] == 1
    assert aggregate["judge_total"] == 1
    assert aggregate["agreement"] is None
    assert aggregate["judge_tokens"] == 30
    assert "[T1 · 90.0分 · 通过]" in aggregate["reason"]
    assert "[T2 · 80.0分 · 通过]" in aggregate["reason"]
    assert [grade.turn_index for grade in grades] == [1, 2]
    assert all(grade.pass_flag is True for grade in grades)
    assert [outcome.turn_index for outcome in outcomes] == [1, 2]


async def test_run_static_multi_turn_judges_rule_and_redline_veto(monkeypatch: Any) -> None:
    async def fake_run_judges(**kwargs: Any) -> tuple[dict[str, Any], list[JudgeOutcome]]:
        turn = int(kwargs["variables"]["current_turn"])
        if turn == 1:
            outcome = _outcome(_models(1)[0], score=90, passed=True)
            aggregate = {
                "pass": True,
                "total_score": 90.0,
                "dimension_scores": _dims(90),
                "error_tags": [],
                "reason": "ok",
                "judge_count": 1,
                "judge_total": 1,
                "policy_notes": [],
                "errors": [],
                "judge_tokens": 5,
                "judge_incomplete": False,
                "incomplete_fatal": False,
            }
        else:
            outcome = _outcome(
                _models(1)[0],
                score=30,
                passed=False,
                data_accuracy=0,
                error_tags=["数值错误/数据幻觉"],
            )
            aggregate = {
                "pass": False,
                "total_score": 30.0,
                "dimension_scores": _dims(30, data_accuracy=0),
                "error_tags": ["数值错误/数据幻觉"],
                "reason": "数据红线",
                "judge_count": 1,
                "judge_total": 1,
                "policy_notes": ["红线策略：数据准确性为 0，强制判为不通过"],
                "errors": [],
                "judge_tokens": 7,
                "judge_incomplete": False,
                "incomplete_fatal": False,
            }
        return aggregate, [outcome]

    monkeypatch.setattr(judge_module, "run_judges", fake_run_judges)
    records = _records()
    records[0]["rule_check"] = {"passed": False, "checks": [{"passed": False}]}
    aggregate, grades, _ = await run_static_multi_turn_judges(
        models=_models(1),
        prompt_template="评分",
        snapshot=_snapshot_static(),
        turn_records=records,
        termination_status="COMPLETED",
        strategy="AVG",
        threshold=60,
    )
    assert grades[0].rule_passed is False
    assert grades[0].pass_flag is False
    assert grades[1].pass_flag is False
    assert grades[1].error_tags == ["数值错误/数据幻觉"]
    assert aggregate["pass"] is False
    assert aggregate["total_score"] == 60.0
    assert aggregate["turn_pass_count"] == 0
    assert "数值错误/数据幻觉" in aggregate["error_tags"]


async def test_run_static_multi_turn_judges_avg_veto_and_agreement(monkeypatch: Any) -> None:
    async def fake_judge_one(model: Any, prompt: str, **kwargs: Any) -> JudgeOutcome:
        turn = 2 if "第 2 / 2 轮" in prompt else 1
        if model.name == "A":
            return _outcome(model, score=90, passed=True, reason=f"A-{turn}")
        if turn == 1:
            return _outcome(model, score=90, passed=True, reason="B-1")
        return _outcome(model, score=50, passed=False, reason="B-2", data_accuracy=20)

    monkeypatch.setattr(judge_module, "_judge_one", fake_judge_one)
    models = _models(2)

    avg_aggregate, avg_grades, _ = await run_static_multi_turn_judges(
        models=models,
        prompt_template="评分 {{current_turn}} {{expected_answer}}",
        snapshot=_snapshot_static(),
        turn_records=_records(),
        termination_status="COMPLETED",
        strategy="AVG",
        threshold=60,
    )
    assert avg_aggregate["judge_count"] == 2
    assert avg_aggregate["judge_total"] == 2
    assert avg_aggregate["agreement"] == 1
    assert avg_grades[0].all_judges_agree is True
    assert avg_grades[1].all_judges_agree is False
    assert avg_grades[1].judge_passed is True  # AVG: 70 >= 60 且至少一位通过
    assert avg_aggregate["pass"] is True

    veto_aggregate, veto_grades, _ = await run_static_multi_turn_judges(
        models=models,
        prompt_template="评分 {{current_turn}} {{expected_answer}}",
        snapshot=_snapshot_static(),
        turn_records=_records(),
        termination_status="COMPLETED",
        strategy="VETO",
        threshold=60,
    )
    assert veto_grades[1].judge_passed is False
    assert veto_grades[1].pass_flag is False
    assert veto_aggregate["pass"] is False
    assert veto_aggregate["agreement"] == 1


async def test_run_static_multi_turn_judges_incomplete_fatal(monkeypatch: Any) -> None:
    async def fake_judge_one(model: Any, prompt: str, **kwargs: Any) -> JudgeOutcome:
        if model.name == "B" and "第 2 / 2 轮" in prompt:
            raise LLMError("B down")
        return _outcome(model, score=90, passed=True)

    monkeypatch.setattr(judge_module, "_judge_one", fake_judge_one)
    aggregate, grades, _ = await run_static_multi_turn_judges(
        models=_models(2),
        prompt_template="评分 {{current_turn}} {{expected_answer}}",
        snapshot=_snapshot_static(),
        turn_records=_records(),
        termination_status="COMPLETED",
        strategy="VETO",
        threshold=60,
    )
    assert grades[1].incomplete_fatal is True
    assert grades[1].pass_flag is False
    assert aggregate["incomplete_fatal"] is True
    assert aggregate["pass"] is False
    assert aggregate["judge_incomplete"] is True
    assert aggregate["successful_judge_count"] == 3  # T1 2 位成功 + T2 1 位成功
    assert aggregate["successful_turn_count"] == 1
    assert aggregate["failed_turns"] == [2]
    assert any("裁判不完整" in note for note in aggregate["policy_notes"])
    assert any("B down" in error for error in aggregate["errors"])


async def test_run_static_multi_turn_judges_fail_fast_and_advisory(
    monkeypatch: Any,
) -> None:
    calls: list[int] = []

    async def fake_run_judges(**kwargs: Any) -> tuple[dict[str, Any], list[JudgeOutcome]]:
        turn = int(kwargs["variables"]["current_turn"])
        calls.append(turn)
        outcome = _outcome(_models(1)[0], score=88, passed=True)
        return (
            {
                "pass": True,
                "total_score": 88.0,
                "dimension_scores": _dims(88),
                "error_tags": [],
                "reason": "ok",
                "judge_count": 1,
                "judge_total": 1,
                "policy_notes": [],
                "errors": [],
                "judge_tokens": 4,
                "judge_incomplete": False,
                "incomplete_fatal": False,
            },
            [outcome],
        )

    monkeypatch.setattr(judge_module, "run_judges", fake_run_judges)
    records = _records()[:1]
    fail_fast_aggregate, fail_fast_grades, _ = await run_static_multi_turn_judges(
        models=_models(1),
        prompt_template="评分",
        snapshot=_snapshot_static(),
        turn_records=records,
        termination_status="COMPLETED",
        strategy="AVG",
        threshold=60,
        fail_fast_aborted=True,
    )
    assert calls == [1]
    assert len(fail_fast_grades) == 1
    assert fail_fast_aggregate["turn_count"] == 1
    assert fail_fast_aggregate["pass"] is False
    assert any("fail_fast" in note for note in fail_fast_aggregate["policy_notes"])

    calls.clear()
    advisory_aggregate, advisory_grades, _ = await run_static_multi_turn_judges(
        models=_models(1),
        prompt_template="评分",
        snapshot=_snapshot_static(),
        turn_records=_records(),
        termination_status="COMPLETED",
        strategy="AVG",
        threshold=60,
        advisory_only=True,
    )
    assert calls == [1, 2]
    assert all(grade.pass_flag is None for grade in advisory_grades)
    assert all(grade.judge_passed is True for grade in advisory_grades)
    assert advisory_aggregate["pass"] is False
    assert advisory_aggregate["turn_pass_count"] == 0
    assert advisory_aggregate["turn_scores"] == [88.0, 88.0]
    assert advisory_aggregate["advisory_only"] is True


async def test_run_static_multi_turn_judges_advisory_failures_leave_none_scores(
    monkeypatch: Any,
) -> None:
    async def fake_judge_one(model: Any, prompt: str, **kwargs: Any) -> JudgeOutcome:
        if "第 2 / 2 轮" in prompt:
            raise LLMError("turn 2 judge down")
        return _outcome(model, score=84, passed=True, reason="turn-1")

    monkeypatch.setattr(judge_module, "_judge_one", fake_judge_one)
    partial_aggregate, partial_grades, partial_outcomes = (
        await run_static_multi_turn_judges(
            models=_models(1),
            prompt_template="评分 {{current_turn}} {{expected_answer}}",
            snapshot=_snapshot_static(),
            turn_records=_records(),
            termination_status="COMPLETED",
            strategy="AVG",
            threshold=60,
            advisory_only=True,
        )
    )
    assert partial_grades[0].total_score == 84
    assert partial_grades[1].total_score is None
    assert partial_grades[1].dimension_scores is None
    assert partial_grades[1].error_tags is None
    assert partial_grades[1].pass_flag is None
    assert partial_aggregate["total_score"] == 84
    assert partial_aggregate["turn_scores"] == [84, None]
    assert any("T2" in note and "质量分裁判不可用" in note for note in partial_aggregate["notes"])
    assert [outcome.turn_index for outcome in partial_outcomes] == [1]

    async def all_fail(model: Any, prompt: str, **kwargs: Any) -> JudgeOutcome:
        raise LLMError("all judge down")

    monkeypatch.setattr(judge_module, "_judge_one", all_fail)
    aggregate, grades, outcomes = await run_static_multi_turn_judges(
        models=_models(1),
        prompt_template="评分 {{current_turn}} {{expected_answer}}",
        snapshot=_snapshot_static(),
        turn_records=_records(),
        termination_status="COMPLETED",
        strategy="AVG",
        threshold=60,
        advisory_only=True,
    )
    assert all(grade.total_score is None for grade in grades)
    assert all(grade.dimension_scores is None for grade in grades)
    assert all(grade.error_tags is None for grade in grades)
    assert all(grade.pass_flag is None for grade in grades)
    assert aggregate["total_score"] is None
    assert aggregate["dimension_scores"] is None
    assert aggregate["turn_scores"] == [None, None]
    assert aggregate["successful_judge_count"] == 0
    assert any("质量分裁判不可用" in note for note in aggregate["notes"])
    assert outcomes == []


def test_export_payloads_and_mcp_compact_trace_keep_turn_grading_fields() -> None:
    dims = _dims(94)
    turn = SimpleNamespace(
        turn_index=2,
        input_source="STATIC",
        query="查超套费",
        simulator_thought=None,
        simulator_status=None,
        hidden_context_released=None,
        rendered_prompt=None,
        request_payload={"method": "POST"},
        response_raw={"mode": "json"},
        final_answer="超套费 27 元",
        session_id="sess-1",
        intent=None,
        generated_sql=None,
        api_params=None,
        raw_db_data={"overage_fee": 27},
        tool_calls=None,
        evidence=None,
        ttft_ms=10.0,
        latency_ms=20.0,
        rule_check={"passed": True, "checks": []},
        simulator_prompt_tokens=0,
        simulator_completion_tokens=0,
        judge_score=94.0,
        judge_pass=True,
        dimension_scores=dims,
        error_tags=["无"],
        judge_reason="本轮理由",
        created_at=None,
        telemetry_tracks=None,
    )
    turn_payload = tasks_api._turn_payload(turn)
    assert turn_payload["judge_score"] == 94.0
    assert turn_payload["judge_pass"] is True
    assert turn_payload["dimension_scores"] == dims
    assert turn_payload["error_tags"] == ["无"]
    assert turn_payload["judge_reason"] == "本轮理由"

    judge = SimpleNamespace(
        model_config_id=1,
        model_name="Judge-A",
        pass_flag=True,
        total_score=94.0,
        dimension_scores=dims,
        error_tags=[],
        reason="ok",
        judge_prompt="prompt",
        raw_response={"pass": True},
        prompt_tokens=10,
        completion_tokens=5,
        turn_index=2,
        created_at=None,
    )
    judge_payload = tasks_api._judge_payload(judge)
    assert judge_payload["turn_index"] == 2
    assert judge_payload["total_score"] == 94.0

    detail = {
        "turns": [turn_payload],
        "judges": [judge_payload],
    }
    compacted = compact_trace(detail)
    compacted_turn = compacted["turns"][0]
    assert compacted_turn["judge_score"] == 94.0
    assert compacted_turn["judge_pass"] is True
    assert compacted_turn["dimension_scores"] == dims
    assert compacted_turn["error_tags"] == ["无"]
    assert compacted_turn["judge_reason"] == "本轮理由"
    assert compacted["judges"][0]["turn_index"] == 2


def test_self_check_and_turn_grade_redaction() -> None:
    outcome = JudgeOutcome(
        model_id=1,
        model_name="ModelName",
        pass_flag=False,
        total_score=20,
        dimension_scores=_dims(20),
        error_tags=["数值错误/数据幻觉"],
        reason="理由",
        raw_response={},
        judge_prompt="prompt",
        turn_index=2,
    )
    text = format_judge_reasons({"pass": False}, [outcome])
    assert "【裁判·T2·ModelName】" in text

    secret = "SECRET-TOKEN-XYZ-123"
    grade = TurnGradeOutcome(
        turn_index=1,
        pass_flag=False,
        judge_passed=True,
        rule_passed=True,
        total_score=80,
        dimension_scores=_dims(80),
        error_tags=[secret],
        reason=f"reason {secret}",
        policy_notes=[f"note {secret}"],
        errors=[f"error {secret}"],
    )
    redacted = _redact_turn_grade(grade, {secret})
    assert secret not in redacted.reason
    assert secret not in json.dumps(redacted.error_tags)
    assert secret not in json.dumps(redacted.policy_notes)
    assert secret not in json.dumps(redacted.errors)
    assert "***REDACTED***" in redacted.reason


# --------------------------------------------------------------------------- #
# 实库 + Mock 端到端
# --------------------------------------------------------------------------- #
async def _db_ready() -> bool:
    try:
        async with SessionLocal() as db:
            await db.execute(text("SELECT 1"))
        return True
    except Exception:
        return False


async def _mocks_ready() -> bool:
    try:
        async with httpx.AsyncClient(timeout=2) as client:
            for port in (8001, 8002):
                response = await client.get(f"http://127.0.0.1:{port}/health")
                if response.status_code != 200:
                    return False
        return True
    except Exception:
        return False


async def _demo_snapshot(code: str) -> tuple[int, dict[str, Any]]:
    async with SessionLocal() as db:
        demo = (
            await db.execute(select(CaseModel).where(CaseModel.code == code))
        ).scalar_one_or_none()
        assert demo is not None, f"演示用例 {code} 未初始化"
        revision = (
            await db.execute(
                select(CaseRevisionModel).where(
                    CaseRevisionModel.case_id == demo.id,
                    CaseRevisionModel.version == demo.current_version,
                )
            )
        ).scalar_one_or_none()
        assert revision is not None and revision.snapshot
        return int(demo.id), dict(revision.snapshot)


async def _cleanup_execution(execution_id: int | None) -> None:
    if execution_id is None:
        return
    async with SessionLocal() as db:
        await db.execute(delete(FactResult).where(FactResult.execution_id == execution_id))
        await db.execute(delete(JudgeResult).where(JudgeResult.execution_id == execution_id))
        await db.execute(delete(TurnTrace).where(TurnTrace.execution_id == execution_id))
        await db.execute(delete(ExecutionRecord).where(ExecutionRecord.id == execution_id))
        await db.commit()


@pytest.fixture(scope="module")
async def api_client() -> AsyncIterator[httpx.AsyncClient]:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用，跳过 API 集成测试")
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test/api/v1", timeout=60
        ) as http:
            response = await http.post(
                "/auth/login", json={"username": "admin", "password": "admin123"}
            )
            assert response.status_code == 200, response.text
            http.headers["Authorization"] = f"Bearer {response.json()['access_token']}"
            yield http


@pytest.mark.asyncio
async def test_executor_static_multi_legacy_persists_and_exposes_api(
    api_client: httpx.AsyncClient,
) -> None:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    if not await _mocks_ready():
        pytest.skip("Mock LLM / Mock Target 不可用")
    case_id, snapshot = await _demo_snapshot("DEMO-STATIC-001")
    execution_id: int | None = None
    try:
        execution_id = await CaseExecutor().execute(
            case_id=case_id, case_version=1, snapshot=snapshot, source="SANDBOX"
        )
        async with SessionLocal() as db:
            record = await db.get(ExecutionRecord, execution_id)
            assert record is not None
            turns = (
                (
                    await db.execute(
                        select(TurnTrace)
                        .where(TurnTrace.execution_id == execution_id)
                        .order_by(TurnTrace.turn_index)
                    )
                )
                .scalars()
                .all()
            )
            judges = (
                (
                    await db.execute(
                        select(JudgeResult)
                        .where(JudgeResult.execution_id == execution_id)
                        .order_by(JudgeResult.id)
                    )
                )
                .scalars()
                .all()
            )
        assert record.status == "PASS", record.error_message
        assert record.pass_flag is True
        assert len(turns) == 2
        assert [judge.turn_index for judge in judges] == [1, 2]
        assert all(judge.pass_flag is True for judge in judges)
        for turn in turns:
            assert turn.judge_score == 94.0
            assert turn.judge_pass is True
            assert set((turn.dimension_scores or {}).keys()) == set(DIM_MAX)
            assert isinstance(turn.error_tags, list)
            assert turn.judge_reason
        assert record.total_score == 94.0
        assert record.judge_result is not None
        assert record.judge_result["scoring_scope"] == "PER_TURN"
        assert record.judge_result["turn_count"] == 2
        assert record.judge_result["turn_scores"] == [94.0, 94.0]
        assert record.judge_result["judge_count"] == 1
        assert "第 2 轮" not in judges[0].judge_prompt
        assert "第 2 / 2 轮" in judges[1].judge_prompt
        assert record.rule_result is not None
        labels = [item["label"] for item in record.rule_result.get("checks") or []]
        assert any(label.startswith("会话级 · ") for label in labels), labels
        assert any(label.startswith("T1 · ") for label in labels), labels

        detail_response = await api_client.get(f"/executions/{execution_id}")
        assert detail_response.status_code == 200, detail_response.text
        detail = detail_response.json()
        assert len(detail["turns"]) == 2
        for item in detail["turns"]:
            assert item["judge_score"] == 94.0
            assert item["judge_pass"] is True
            assert set(item["dimension_scores"].keys()) == set(DIM_MAX)
            assert item["judge_reason"]
            assert isinstance(item["error_tags"], list)
        assert sorted(item["turn_index"] for item in detail["judges"]) == [1, 2]

        compare_response = await api_client.get(
            f"/cases/compare/runs?run_a={execution_id}&run_b={execution_id}"
        )
        assert compare_response.status_code == 200, compare_response.text
        compare = compare_response.json()
        for side_name in ("left", "right"):
            compare_turns = compare[side_name]["turns"]
            assert len(compare_turns) == 2
            for item in compare_turns:
                assert item["judge_score"] == 94.0
                assert item["judge_pass"] is True
                assert set(item["dimension_scores"].keys()) == set(DIM_MAX)
                assert isinstance(item["error_tags"], list)
                assert item["judge_reason"]

        raw_response = await api_client.get(f"/executions/{execution_id}/raw")
        assert raw_response.status_code == 200, raw_response.text
        raw = raw_response.json()
        prompts = {item["turn"]: item["judge_prompt"] for item in raw["turns"]}
        assert prompts[1] and "第 1 / 2 轮" in prompts[1]
        assert prompts[2] and "第 2 / 2 轮" in prompts[2]
        assert any(item.get("turn_index") == 1 for item in raw["judges"])
        assert any(item.get("turn_index") == 2 for item in raw["judges"])
    finally:
        await _cleanup_execution(execution_id)


@pytest.mark.asyncio
async def test_executor_static_multi_answer_contract_keeps_gates_and_turn_quality() -> None:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    if not await _mocks_ready():
        pytest.skip("Mock LLM / Mock Target 不可用")
    case_id, snapshot = await _demo_snapshot("DEMO-STATIC-001")
    snapshot.update(
        {
            "grading_mode": "ANSWER_CONTRACT",
            "input_type": "CLEAR",
            "response_contract": None,
            "as_of": "2026-10",
            "answer_envelope": {
                "must": [
                    {
                        "id": "overage_fee",
                        "kind": "scalar",
                        "label": "超套费",
                        "value": 27.0,
                        "tolerance": 0.01,
                    }
                ],
                "may": [],
                "must_not": [],
                "extras_policy": "lenient",
            },
        }
    )
    execution_id: int | None = None
    try:
        execution_id = await CaseExecutor().execute(
            case_id=case_id, case_version=1, snapshot=snapshot, source="SANDBOX"
        )
        async with SessionLocal() as db:
            record = await db.get(ExecutionRecord, execution_id)
            assert record is not None
            turns = (
                (
                    await db.execute(
                        select(TurnTrace)
                        .where(TurnTrace.execution_id == execution_id)
                        .order_by(TurnTrace.turn_index)
                    )
                )
                .scalars()
                .all()
            )
            judges = (
                (
                    await db.execute(
                        select(JudgeResult)
                        .where(JudgeResult.execution_id == execution_id)
                        .order_by(JudgeResult.id)
                    )
                )
                .scalars()
                .all()
            )
        assert record.status == "PASS", record.error_message
        assert record.pass_flag is True
        assert record.answer_grading is not None
        assert record.answer_grading["passed"] is True
        assert all(bool(value) for value in record.answer_grading["gates"].values())
        assert record.total_score == record.answer_grading["total_score"]
        assert [judge.turn_index for judge in judges] == [1, 2]
        for turn in turns:
            assert turn.judge_score == 94.0
            assert turn.judge_pass is None
            assert set((turn.dimension_scores or {}).keys()) == set(DIM_MAX)
            assert turn.judge_reason
        assert record.judge_result is not None
        quality = record.judge_result["quality"]
        assert quality["scoring_scope"] == "PER_TURN"
        assert quality["advisory_only"] is True
        assert quality["turn_count"] == 2
        assert quality["total_score"] == 94.0
    finally:
        await _cleanup_execution(execution_id)


@pytest.mark.asyncio
async def test_executor_single_and_dynamic_multi_remain_session_level() -> None:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    if not await _mocks_ready():
        pytest.skip("Mock LLM / Mock Target 不可用")
    single_case_id, single_snapshot = await _demo_snapshot("DEMO-SINGLE-001")
    single_execution_id: int | None = None
    try:
        single_execution_id = await CaseExecutor().execute(
            case_id=single_case_id,
            case_version=1,
            snapshot=single_snapshot,
            source="SANDBOX",
        )
        async with SessionLocal() as db:
            single_turns = (
                (
                    await db.execute(
                        select(TurnTrace).where(
                            TurnTrace.execution_id == single_execution_id
                        )
                    )
                )
                .scalars()
                .all()
            )
            single_judges = (
                (
                    await db.execute(
                        select(JudgeResult).where(
                            JudgeResult.execution_id == single_execution_id
                        )
                    )
                )
                .scalars()
                .all()
            )
        assert len(single_turns) == 1
        assert single_turns[0].judge_score is None
        assert single_turns[0].judge_pass is None
        assert single_turns[0].dimension_scores is None
        assert single_turns[0].error_tags is None
        assert single_turns[0].judge_reason is None
        assert single_judges and all(judge.turn_index is None for judge in single_judges)
    finally:
        await _cleanup_execution(single_execution_id)

    dynamic_case_id, dynamic_snapshot = await _demo_snapshot("DEMO-DYNAMIC-001")
    dynamic_snapshot["max_turns"] = 2
    dynamic_execution_id: int | None = None
    try:
        dynamic_execution_id = await CaseExecutor().execute(
            case_id=dynamic_case_id,
            case_version=1,
            snapshot=dynamic_snapshot,
            source="SANDBOX",
        )
        async with SessionLocal() as db:
            dynamic_turns = (
                (
                    await db.execute(
                        select(TurnTrace).where(
                            TurnTrace.execution_id == dynamic_execution_id
                        )
                    )
                )
                .scalars()
                .all()
            )
            dynamic_judges = (
                (
                    await db.execute(
                        select(JudgeResult).where(
                            JudgeResult.execution_id == dynamic_execution_id
                        )
                    )
                )
                .scalars()
                .all()
            )
        assert dynamic_turns
        assert all(turn.judge_score is None for turn in dynamic_turns)
        assert all(turn.judge_pass is None for turn in dynamic_turns)
        assert all(turn.dimension_scores is None for turn in dynamic_turns)
        assert all(turn.error_tags is None for turn in dynamic_turns)
        assert all(turn.judge_reason is None for turn in dynamic_turns)
        assert dynamic_judges and all(
            judge.turn_index is None for judge in dynamic_judges
        )
    finally:
        await _cleanup_execution(dynamic_execution_id)


def test_fail_fast_rule_merge_unit_path() -> None:
    """fail_fast 中断时不校验 session_expected，规则结果仅含已执行轮次。"""
    turn1 = evaluate_rules("没有金额", {"amounts": [{"label": "账单总额", "value": 268.5}]})
    merged = merge_rule_results([turn1], session_result=None)
    assert merged.passed is False
    assert [check.label for check in merged.checks] == ["T1 · 账单总额"]


async def _fetch_execution_bundle(
    execution_id: int,
) -> tuple[ExecutionRecord, list[TurnTrace], list[JudgeResult]]:
    async with SessionLocal() as db:
        record = await db.get(ExecutionRecord, execution_id)
        assert record is not None
        turns = (
            (
                await db.execute(
                    select(TurnTrace)
                    .where(TurnTrace.execution_id == execution_id)
                    .order_by(TurnTrace.turn_index)
                )
            )
            .scalars()
            .all()
        )
        judges = (
            (
                await db.execute(
                    select(JudgeResult)
                    .where(JudgeResult.execution_id == execution_id)
                    .order_by(JudgeResult.id)
                )
            )
            .scalars()
            .all()
        )
    return record, list(turns), list(judges)


def _answer_contract_snapshot(base: dict[str, Any]) -> dict[str, Any]:
    snapshot = copy.deepcopy(base)
    snapshot.update(
        {
            "grading_mode": "ANSWER_CONTRACT",
            "input_type": "CLEAR",
            "response_contract": None,
            "as_of": "2026-10",
            "answer_envelope": {
                "must": [
                    {
                        "id": "overage_fee",
                        "kind": "scalar",
                        "label": "超套费",
                        "value": 27.0,
                        "tolerance": 0.01,
                    }
                ],
                "may": [],
                "must_not": [],
                "extras_policy": "lenient",
            },
        }
    )
    return snapshot


@pytest.mark.asyncio
async def test_executor_static_multi_session_rule_failure_syncs_judge_result_and_self_check() -> None:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    if not await _mocks_ready():
        pytest.skip("Mock LLM / Mock Target 不可用")
    case_id, base_snapshot = await _demo_snapshot("DEMO-STATIC-001")
    snapshot = copy.deepcopy(base_snapshot)
    snapshot["session_expected"] = {
        **(snapshot.get("session_expected") or {}),
        "expected_rules": {"must_contain": ["会话级绝对不存在的校验关键字XYZ"]},
    }
    execution_id: int | None = None
    try:
        execution_id = await CaseExecutor().execute(
            case_id=case_id,
            case_version=1,
            snapshot=snapshot,
            source="SANDBOX",
            enable_self_check=True,
        )
        record, turns, judges = await _fetch_execution_bundle(execution_id)
        assert record.status == "FAIL"
        assert record.pass_flag is False
        assert record.judge_result is not None
        assert record.judge_result["pass"] is False
        assert any(
            "会话级规则硬校验未通过" in str(note)
            for note in record.judge_result.get("policy_notes") or []
        )
        assert record.rule_result is not None
        assert record.rule_result["passed"] is False
        assert any(
            str(item.get("label", "")).startswith("会话级 · ")
            and item.get("passed") is False
            for item in record.rule_result.get("checks") or []
        )
        assert len(turns) == 2
        assert all(turn.judge_pass is True for turn in turns)
        assert len(judges) == 2
        assert all(judge.pass_flag is True for judge in judges)
        assert record.self_check is not None
        assert record.self_check.get("status") == "DONE"
    finally:
        await _cleanup_execution(execution_id)


@pytest.mark.asyncio
async def test_executor_static_multi_answer_contract_quality_failures_are_unavailable(
    monkeypatch: Any,
) -> None:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    if not await _mocks_ready():
        pytest.skip("Mock LLM / Mock Target 不可用")
    case_id, base_snapshot = await _demo_snapshot("DEMO-STATIC-001")
    snapshot = _answer_contract_snapshot(base_snapshot)
    original_judge_one = judge_module._judge_one

    async def always_fail(model: Any, prompt: str, **kwargs: Any) -> JudgeOutcome:
        raise LLMError("judge down")

    execution_ids: list[int] = []
    try:
        monkeypatch.setattr(judge_module, "_judge_one", always_fail)
        all_fail_id = await CaseExecutor().execute(
            case_id=case_id, case_version=1, snapshot=snapshot, source="SANDBOX"
        )
        execution_ids.append(all_fail_id)
        record, turns, judges = await _fetch_execution_bundle(all_fail_id)
        assert record.status == "PASS", record.error_message
        assert record.pass_flag is True
        assert record.answer_grading is not None
        assert record.answer_grading["passed"] is True
        assert record.judge_result is not None
        quality = record.judge_result["quality"]
        assert quality["total_score"] is None
        assert quality["dimension_scores"] is None
        assert any("质量分裁判不可用" in note for note in quality.get("notes") or [])
        assert judges == []
        for turn in turns:
            assert turn.judge_score is None
            assert turn.judge_pass is None
            assert turn.dimension_scores is None
            assert turn.error_tags is None
            assert turn.judge_reason is None

        async def fail_turn2(model: Any, prompt: str, **kwargs: Any) -> JudgeOutcome:
            if "第 2 / 2 轮" in prompt:
                raise LLMError("turn 2 judge down")
            return await original_judge_one(model, prompt, **kwargs)

        monkeypatch.setattr(judge_module, "_judge_one", fail_turn2)
        partial_fail_id = await CaseExecutor().execute(
            case_id=case_id, case_version=1, snapshot=snapshot, source="SANDBOX"
        )
        execution_ids.append(partial_fail_id)
        partial_record, partial_turns, partial_judges = await _fetch_execution_bundle(
            partial_fail_id
        )
        assert partial_record.status == "PASS", partial_record.error_message
        assert partial_record.pass_flag is True
        assert partial_record.answer_grading is not None
        assert partial_record.answer_grading["passed"] is True
        assert partial_turns[0].judge_score is not None
        assert partial_turns[0].judge_score > 0
        assert partial_turns[1].judge_score is None
        assert partial_turns[1].judge_pass is None
        assert partial_turns[1].dimension_scores is None
        assert partial_turns[1].error_tags is None
        assert partial_turns[1].judge_reason is None
        assert [judge.turn_index for judge in partial_judges] == [1]
        partial_quality = partial_record.judge_result["quality"]
        assert partial_quality["total_score"] == partial_turns[0].judge_score
        assert partial_quality["dimension_scores"] == partial_turns[0].dimension_scores
        assert partial_quality["turn_scores"] == [partial_turns[0].judge_score, None]
        assert any(
            "T2" in note and "质量分裁判不可用" in note
            for note in partial_quality.get("notes") or []
        )
    finally:
        for execution_id in execution_ids:
            await _cleanup_execution(execution_id)


@pytest.mark.asyncio
async def test_executor_static_multi_fail_fast_interrupts_and_skips_session_rules() -> None:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    if not await _mocks_ready():
        pytest.skip("Mock LLM / Mock Target 不可用")
    case_id, base_snapshot = await _demo_snapshot("DEMO-STATIC-001")
    snapshot = copy.deepcopy(base_snapshot)
    snapshot["fail_fast"] = True
    snapshot["turns"][0]["expected_rules"] = {
        "must_contain": ["第一轮绝对不存在的fail_fast关键字"]
    }
    execution_id: int | None = None
    try:
        execution_id = await CaseExecutor().execute(
            case_id=case_id, case_version=1, snapshot=snapshot, source="SANDBOX"
        )
        record, turns, judges = await _fetch_execution_bundle(execution_id)
        assert record.status == "FAIL"
        assert record.pass_flag is False
        assert record.judge_result is not None
        assert record.judge_result["pass"] is False
        assert record.judge_result["turn_count"] == 1
        assert any(
            "fail_fast" in str(note)
            for note in record.judge_result.get("policy_notes") or []
        )
        assert len(turns) == 1
        assert turns[0].judge_score is not None
        assert len(judges) == 1
        assert record.rule_result is not None
        labels = [item["label"] for item in record.rule_result.get("checks") or []]
        assert labels and all(label.startswith("T1 · ") for label in labels)
        assert not any(label.startswith("会话级 · ") for label in labels)
    finally:
        await _cleanup_execution(execution_id)


@pytest.mark.asyncio
async def test_executor_static_multi_incomplete_fatal_reports_turn_counts(
    monkeypatch: Any,
) -> None:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    if not await _mocks_ready():
        pytest.skip("Mock LLM / Mock Target 不可用")
    case_id, snapshot = await _demo_snapshot("DEMO-STATIC-001")
    original_judge_one = judge_module._judge_one

    async def fail_turn2(model: Any, prompt: str, **kwargs: Any) -> JudgeOutcome:
        if "第 2 / 2 轮" in prompt:
            raise LLMError("T2 judge down")
        return await original_judge_one(model, prompt, **kwargs)

    execution_id: int | None = None
    try:
        monkeypatch.setattr(judge_module, "_judge_one", fail_turn2)
        execution_id = await CaseExecutor().execute(
            case_id=case_id, case_version=1, snapshot=snapshot, source="SANDBOX"
        )
        record, turns, judges = await _fetch_execution_bundle(execution_id)
        assert record.status == "ERROR"
        assert record.pass_flag is False
        assert record.error_kind == "JUDGE_UNAVAILABLE"
        message = record.error_message or ""
        assert "逐轮裁判不完整（成功轮次 1 / 总轮次 2" in message
        assert "失败轮次 T2" in message
        assert "成功 1 / 配置 1" not in message
        assert record.judge_result is not None
        assert record.judge_result["pass"] is False
        assert record.judge_result["successful_judge_count"] == 1
        assert record.judge_result["successful_turn_count"] == 1
        assert record.judge_result["failed_turns"] == [2]
        assert len(turns) == 2
        assert turns[0].judge_score is not None
        assert turns[1].judge_score is None
        assert turns[1].judge_pass is None
        assert turns[1].dimension_scores is None
        assert turns[1].error_tags is None
        assert turns[1].judge_reason is None
        assert [judge.turn_index for judge in judges] == [1]
    finally:
        await _cleanup_execution(execution_id)

