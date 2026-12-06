"""轮次链聚合状态：根任务不能在第 1 轮结束时就显示整条链完成。"""

from __future__ import annotations

from agent_eval.services.engine.chain_state import ChainRound, derive_chain_state


def test_first_round_completed_next_round_running_keeps_chain_running() -> None:
    state = derive_chain_state(
        schedule_active=True,
        repeat_rounds=3,
        rounds=[
            ChainRound(1, 1, "COMPLETED"),
            ChainRound(2, 2, "RUNNING"),
        ],
    )

    assert state.status == "RUNNING"
    assert state.active_run_id == 2
    assert state.finished_rounds == 1


def test_all_rounds_completed_is_completed() -> None:
    state = derive_chain_state(
        schedule_active=False,
        repeat_rounds=2,
        rounds=[
            ChainRound(1, 1, "COMPLETED"),
            ChainRound(2, 2, "COMPLETED"),
        ],
    )

    assert state.status == "COMPLETED"
    assert state.active_run_id is None
    assert state.finished_rounds == 2


def test_gap_between_rounds_is_pending_not_completed() -> None:
    state = derive_chain_state(
        schedule_active=True,
        repeat_rounds=3,
        rounds=[ChainRound(1, 1, "COMPLETED")],
    )

    assert state.status == "PENDING"
    assert state.active_run_id is None


def test_stopped_before_all_rounds_is_aborted() -> None:
    state = derive_chain_state(
        schedule_active=False,
        repeat_rounds=3,
        rounds=[ChainRound(1, 1, "COMPLETED")],
    )

    assert state.status == "ABORTED"


def test_stopped_chain_with_pending_round_is_aborted_not_pending() -> None:
    state = derive_chain_state(
        schedule_active=False,
        repeat_rounds=3,
        rounds=[
            ChainRound(1, 1, "COMPLETED"),
            ChainRound(2, 2, "PENDING"),
        ],
    )

    assert state.status == "ABORTED"
    assert state.active_run_id is None


def test_latest_failed_round_wins() -> None:
    state = derive_chain_state(
        schedule_active=True,
        repeat_rounds=3,
        rounds=[
            ChainRound(1, 1, "COMPLETED"),
            ChainRound(2, 2, "FAILED"),
        ],
    )

    assert state.status == "FAILED"


def test_no_rounds_with_active_chain_is_pending() -> None:
    state = derive_chain_state(
        schedule_active=True,
        repeat_rounds=3,
        rounds=[],
    )

    assert state.status == "PENDING"


def test_duplicate_round_does_not_fake_completion() -> None:
    """重复的第 1 轮不能凑满轮数，链必须仍等待第 3 轮。"""
    state = derive_chain_state(
        schedule_active=True,
        repeat_rounds=3,
        rounds=[
            ChainRound(1, 1, "COMPLETED"),
            ChainRound(2, 1, "COMPLETED"),
            ChainRound(3, 2, "COMPLETED"),
        ],
    )

    assert state.status == "PENDING"
    assert state.finished_rounds == 2
