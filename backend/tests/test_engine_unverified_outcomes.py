"""WP-04：执行器对「判分未验证 / 裁判不完整」的收口（不依赖真实 LLM / 被测系统）。"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Self

import pytest

from agent_eval.services.engine import executor as executor_module
from agent_eval.services.engine.executor import CaseExecutor, ConversationResult, RunOutcome
from agent_eval.services.grading.types import (
    AnswerGrading,
    BehaviorResult,
)

pytestmark = pytest.mark.asyncio


def _base() -> RunOutcome:
    return RunOutcome(
        status="FAIL",
        pass_flag=False,
        total_score=0.0,
        termination_status="COMPLETED",
        turns_used=1,
        latency_ms=1.0,
        ttft_ms=None,
        simulator_tokens=0,
        judge_tokens=0,
        rule_result=None,
        judge_result=None,
        judges=[],
    )


def _conversation() -> ConversationResult:
    return ConversationResult(
        records=[{"query": "q", "final_answer": "我们非常重视您的体验。"}],
        termination="COMPLETED",
    )


def _ctx() -> SimpleNamespace:
    return SimpleNamespace(
        judge_models=[],
        judge_prompt="评分",
        judge_strategy="VETO",
        pass_threshold=60.0,
    )


def _unverified_grading(reason: str) -> AnswerGrading:
    return AnswerGrading(
        passed=False,
        gates={"safety": True, "behavior": True, "facts": False, "extras": True},
        scorecard={"fact_completeness": None},
        total_score=50.0,
        facts=[],
        extras=[],
        behavior=BehaviorResult(detected="answer"),
        diagnostics={},
        root_cause=None,
        lucky_pass=False,
        unverified=True,
        unverified_reason=reason,
        notes=["全部 Must 事实无法验证，判为未验证"],
    )


@pytest.mark.parametrize(
    ("reason", "expected_kind"),
    [
        ("CONTRACT_UNVERIFIED", "CONTRACT_UNVERIFIED"),
        ("GRADING_UNVERIFIED", "GRADING_UNVERIFIED"),
        (None, "GRADING_UNVERIFIED"),
    ],
)
async def test_contract_unverified_lands_as_retryable_or_config_error(
    monkeypatch: pytest.MonkeyPatch, reason: str | None, expected_kind: str
) -> None:
    """P0-05：全部 Must 无法验证 → ExecutionStatus.ERROR + 明确 error_kind，绝不落 PASS。"""
    monkeypatch.setattr(
        "agent_eval.services.grading.grade_answer",
        lambda **kwargs: _grading_value(_unverified_grading(reason)),
    )
    monkeypatch.setattr(
        executor_module, "run_judges", lambda **kwargs: _grading_value((None, []))
    )
    outcome = await CaseExecutor()._complete_contract(
        _ctx(),  # type: ignore[arg-type]
        {"grading_mode": "ANSWER_CONTRACT", "as_of": "2026-10"},
        _conversation(),
        _base(),
    )
    assert outcome.status == "ERROR"
    assert outcome.pass_flag is False
    assert outcome.error_kind == expected_kind
    assert expected_kind in (outcome.error_message or "")
    assert outcome.answer_grading["passed"] is False
    assert outcome.answer_grading["unverified"] is True
    assert outcome.judge_result["passed"] is False
    assert outcome.judge_result["unverified_reason"] == reason


async def test_contract_unverified_is_retryable_only_for_grading_reason() -> None:
    from agent_eval.services.engine.error_policy import (
        ERROR_KIND_CONTRACT_UNVERIFIED,
        ERROR_KIND_GRADING_UNVERIFIED,
        RETRYABLE_ERROR_KINDS,
    )

    assert ERROR_KIND_GRADING_UNVERIFIED in RETRYABLE_ERROR_KINDS
    assert ERROR_KIND_CONTRACT_UNVERIFIED not in RETRYABLE_ERROR_KINDS


async def test_legacy_mode_incomplete_fatal_judges_land_as_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-08：3 裁判 MAJORITY（1 PASS + 2 LLMError）→ ERROR(JUDGE_UNAVAILABLE)，而非 PASS。"""
    aggregate = {
        "pass": False,
        "total_score": 90.0,
        "judge_tokens": 3,
        "judge_count": 1,
        "judge_total": 3,
        "errors": ["B: down", "C: down"],
        "incomplete_fatal": True,
        "judge_incomplete": True,
        "policy_notes": ["裁判不完整：2 个裁判调用失败"],
    }
    monkeypatch.setattr(
        executor_module, "run_judges", lambda **kwargs: _grading_value((aggregate, []))
    )
    outcome = await CaseExecutor()._complete(
        SimpleNamespace(
            judge_models=[SimpleNamespace(name="A"), SimpleNamespace(name="B"), SimpleNamespace(name="C")],
            judge_prompt="评分",
            judge_strategy="MAJORITY",
            pass_threshold=60.0,
        ),  # type: ignore[arg-type]
        {"grading_mode": "LEGACY"},
        _conversation(),
        1.0,
    )
    assert outcome.status == "ERROR"
    assert outcome.pass_flag is False
    assert outcome.error_kind == "JUDGE_UNAVAILABLE"
    assert "裁判调用不完整" in (outcome.error_message or "")
    assert outcome.judges == []


async def test_finalize_persists_error_kind(monkeypatch: pytest.MonkeyPatch) -> None:
    """_finalize 把 outcome.error_kind 落库（供重试策略 / 报表分类使用）。"""
    captured: dict[str, Any] = {}

    class _FakeRecord:
        status = "RUNNING"

    record = _FakeRecord()
    executor = CaseExecutor()

    async def fake_lock(db: Any, execution_id: int, fence: Any, **kwargs: Any) -> Any:
        # AUDIT-006：锁外预检以 for_update=False 调用同一方法，这里一并兼容。
        return record

    monkeypatch.setattr(CaseExecutor, "_lock_fenced_record", staticmethod(fake_lock))

    class _Session:
        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *exc_info: object) -> None:
            return None

        async def execute(self, *args: Any, **kwargs: Any) -> None:
            return None

        def add(self, *args: Any, **kwargs: Any) -> None:
            return None

        async def commit(self) -> None:
            captured["error_kind"] = getattr(record, "error_kind", None)

        async def rollback(self) -> None:
            return None

    monkeypatch.setattr(executor_module, "SessionLocal", lambda: _Session())
    outcome = _base()
    outcome.status = "ERROR"
    outcome.error_kind = "GRADING_UNVERIFIED"
    outcome.error_message = "unverified"
    assert (
        await executor._finalize(1, outcome, SimpleNamespace(simulator_prompt_version=1, judge_prompt_version=1))  # type: ignore[arg-type]
        is True
    )
    assert captured["error_kind"] == "GRADING_UNVERIFIED"


async def _grading_value(*args: Any, **kwargs: Any) -> Any:
    return args[0] if args else None
