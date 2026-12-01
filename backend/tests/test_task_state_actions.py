"""动作闭环单元测试：available_actions 必须与后端可执行能力一致。"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

from billing_qa.services.engine.task_state import available_actions


def _task(**overrides):
    values = {
        "task_role": "RUN",
        "schedule_type": "IMMEDIATE",
        "status": "COMPLETED",
        "schedule_active": False,
        "scheduled_at": None,
        "schedule_source_id": None,
        "repeat_rounds": 1,
        "round_index": 1,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_plan_actions_have_no_dead_edit() -> None:
    plan = _task(
        task_role="PLAN",
        schedule_type="DAILY",
        status="SCHEDULED",
        schedule_active=True,
    )
    actions = available_actions(plan)
    assert actions == ["run_now", "stop_plan", "edit_runtime"]


def test_stopped_plan_enable_only_when_time_still_valid() -> None:
    future = _task(
        task_role="PLAN",
        schedule_type="SCHEDULED",
        status="ABORTED",
        scheduled_at=datetime.now() + timedelta(hours=1),
    )
    assert available_actions(future) == ["enable_plan"]
    past = _task(
        task_role="PLAN",
        schedule_type="SCHEDULED",
        status="ABORTED",
        scheduled_at=datetime.now() - timedelta(hours=1),
    )
    assert available_actions(past) == []


def test_retry_actions_only_when_targets_exist() -> None:
    no_targets = _task(status="COMPLETED")
    assert "retry_failed" not in available_actions(no_targets)
    assert "retry_cases" not in available_actions(no_targets)

    with_targets = _task(status="COMPLETED")
    actions = available_actions(
        with_targets, retry_failed_targets=2, retry_case_targets=1
    )
    assert "retry_failed" in actions
    assert "retry_cases" in actions

    only_unrun = available_actions(
        _task(status="FAILED"), retry_failed_targets=1, retry_case_targets=0
    )
    assert "retry_failed" in only_unrun
    assert "retry_cases" not in only_unrun


def test_failed_middle_round_offers_continue_but_not_dead_stop() -> None:
    failed = _task(
        status="FAILED",
        schedule_active=True,
        repeat_rounds=3,
        round_index=2,
    )
    actions = available_actions(failed, unfinished_cases=1, retry_failed_targets=1)
    assert "continue_rounds" in actions
    assert "stop_plan" not in actions
    assert "resume" in actions


def test_completed_chain_root_still_offers_stop() -> None:
    root = _task(status="COMPLETED", schedule_active=True, repeat_rounds=3)
    assert "stop_plan" in available_actions(root)


def test_triggered_plan_does_not_offer_runtime_edit() -> None:
    """已触发计划行状态为 COMPLETED，运行时调整接口不接受该状态。"""
    triggered = _task(
        task_role="PLAN",
        schedule_type="SCHEDULED",
        status="COMPLETED",
        schedule_active=True,
        repeat_rounds=3,
    )
    actions = available_actions(triggered)
    assert "edit_runtime" not in actions
    assert "stop_plan" in actions


def test_chain_root_does_not_offer_single_abort() -> None:
    """链根的终止统一走 stop_plan，避免“终止当前轮但链继续”的半停止。"""
    pending = _task(status="PENDING", schedule_active=True, repeat_rounds=3)
    actions = available_actions(pending)
    assert "start" in actions
    assert "stop_plan" in actions
    assert "abort" not in actions

    running = _task(status="RUNNING", schedule_active=True, repeat_rounds=3)
    actions = available_actions(running)
    assert "stop_plan" in actions
    assert "abort" not in actions


def test_retry_queue_running_still_offers_more_case_retries() -> None:
    running = _task(status="RUNNING")
    assert "retry_cases" not in available_actions(running)
    assert "retry_cases" in available_actions(running, retrying_cases=1)
