"""单笔执行实时事件：线上契约（false / 0 不能被 exclude_none 丢掉）。"""

from __future__ import annotations

from datetime import datetime

from agent_eval.core.event_bus import event_bus
from agent_eval.schemas.task import ExecutionProgressEvent
from agent_eval.services.engine.executor import _publish_execution_event


def test_status_event_keeps_false_and_zero_values() -> None:
    event = ExecutionProgressEvent(
        type="status",
        execution_id=11,
        status="FAIL",
        pass_flag=False,
        total_score=0.0,
        turns_used=0,
        timestamp=datetime.now(),
    )

    data = event.model_dump(mode="json", exclude_none=True)

    assert data["type"] == "status"
    assert data["execution_id"] == 11
    assert data["status"] == "FAIL"
    assert data["pass_flag"] is False
    assert data["total_score"] == 0.0
    assert data["turns_used"] == 0
    # 空字段不进入帧，避免事件体无谓膨胀
    assert "turn" not in data
    assert "phase" not in data


def test_snapshot_event_carries_reconcile_fields() -> None:
    event = ExecutionProgressEvent(
        type="snapshot",
        execution_id=12,
        status="RUNNING",
        turns_used=3,
        max_turns=5,
        turn_count=3,
        timestamp=datetime.now(),
    )

    data = event.model_dump(mode="json", exclude_none=True)

    assert data["turn_count"] == 3
    assert data["turns_used"] == 3
    assert data["max_turns"] == 5


async def test_executor_phase_event_reaches_execution_subscriber() -> None:
    queue = await event_bus.subscribe_execution(9001)
    try:
        await _publish_execution_event(
            9001,
            event_type="phase",
            status="RUNNING",
            phase="AGENT",
            turn_index=2,
        )
        event = await queue.get()

        assert event["type"] == "phase"
        assert event["execution_id"] == 9001
        assert event["phase"] == "AGENT"
        assert event["turn_index"] == 2
        # 没有值的字段不进入帧
        assert "turn" not in event
        assert "pass_flag" not in event
    finally:
        await event_bus.unsubscribe_execution(9001, queue)
