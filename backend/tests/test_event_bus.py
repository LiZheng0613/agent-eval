"""事件总线：任务列表全量订阅与按任务订阅互不干扰。"""

from __future__ import annotations

import asyncio

import pytest

from billing_qa.core.event_bus import EventBus


async def test_global_subscriber_receives_all_tasks() -> None:
    bus = EventBus()
    global_queue = await bus.subscribe_all()
    task_queue = await bus.subscribe(1)
    try:
        await bus.publish(1, {"task_id": 1, "status": "RUNNING"})
        await bus.publish(2, {"task_id": 2, "status": "COMPLETED"})

        assert await global_queue.get() == {"task_id": 1, "status": "RUNNING"}
        assert await global_queue.get() == {"task_id": 2, "status": "COMPLETED"}
        # 单任务订阅只收到自己任务的事件
        assert await task_queue.get() == {"task_id": 1, "status": "RUNNING"}
        assert task_queue.empty()
    finally:
        await bus.unsubscribe(1, task_queue)
        await bus.unsubscribe_all(global_queue)


async def test_project_subscriber_drops_events_without_project_id() -> None:
    """Fail-Closed：缺少 project_id 的事件不得投递给项目订阅者。"""
    bus = EventBus()
    queue = await bus.subscribe_project(77)
    try:
        await bus.publish(1, {"task_id": 1, "status": "RUNNING"})
        assert queue.empty()
        await bus.publish(1, {"task_id": 1, "status": "RUNNING", "project_id": 77})
        assert (await queue.get())["project_id"] == 77
    finally:
        await bus.unsubscribe_all(queue)


async def test_execution_subscriber_is_isolated() -> None:
    bus = EventBus()
    execution_queue = await bus.subscribe_execution(11)
    other_queue = await bus.subscribe_execution(22)
    task_queue = await bus.subscribe(1)
    try:
        await bus.publish_execution(11, {"execution_id": 11, "type": "turn"})
        await bus.publish_execution(22, {"execution_id": 22, "type": "status"})

        assert await execution_queue.get() == {"execution_id": 11, "type": "turn"}
        assert execution_queue.empty()
        # 其他执行与任务订阅都不应收到单笔执行事件
        assert (await other_queue.get())["execution_id"] == 22
        assert task_queue.empty()
    finally:
        await bus.unsubscribe_execution(11, execution_queue)
        await bus.unsubscribe_execution(22, other_queue)
        await bus.unsubscribe(1, task_queue)


async def test_terminal_event_prioritizes_full_execution_queue() -> None:
    bus = EventBus()
    queue = await bus.subscribe_execution(33)
    try:
        # 先塞满普通轮次事件；再推终态，终态必须能挤掉积压事件入队。
        for index in range(queue.maxsize):
            await bus.publish_execution(33, {"execution_id": 33, "type": "turn", "index": index})
        assert queue.full()

        await bus.publish_execution(33, {"execution_id": 33, "type": "status", "status": "FAIL"})

        remaining = []
        while not queue.empty():
            remaining.append(queue.get_nowait())
        assert remaining == [{"execution_id": 33, "type": "status", "status": "FAIL"}]
    finally:
        await bus.unsubscribe_execution(33, queue)


async def test_redis_fanout_between_event_bus_instances() -> None:
    """Redis 可用时，一个实例发布的事件应能到达另一个实例的本地订阅者。"""
    publisher = EventBus()
    subscriber = EventBus()
    await publisher.start()
    await subscriber.start()
    if not publisher.remote_enabled or not subscriber.remote_enabled:
        await publisher.stop()
        await subscriber.stop()
        pytest.skip("Redis 不可用")

    queue = await subscriber.subscribe(987654321)
    try:
        await publisher.publish(987654321, {"task_id": 987654321, "type": "status"})
        event = await asyncio.wait_for(queue.get(), timeout=3)
        assert event == {"task_id": 987654321, "type": "status"}
    finally:
        await subscriber.unsubscribe(987654321, queue)
        await publisher.stop()
        await subscriber.stop()


async def test_project_subscriber_receives_event_with_none_project_id_when_published_with_project() -> None:
    """P1-06：TaskProgressEvent.model_dump() 自带 project_id=None 时，发布方传入的 project_id 必须覆盖空值。"""
    from datetime import datetime

    from billing_qa.schemas.task import TaskProgressEvent

    bus = EventBus()
    queue = await bus.subscribe_project("proj-1")
    try:
        event = TaskProgressEvent(
            type="progress",
            task_id=1,
            status="RUNNING",
            control_state="RUNNING",
            progress=10.0,
            finished_cases=1,
            total_cases=2,
            pass_count=1,
            fail_count=0,
            error_count=0,
            max_turns_count=0,
            timestamp=datetime.now(),
        ).model_dump(mode="json")
        assert event.get("project_id") is None
        await bus.publish(1, event, project_id="proj-1")
        received = await queue.get()
        assert received["project_id"] == "proj-1"
        # 事件已带真实 project_id 时不被覆盖
        await bus.publish(1, {"task_id": 1, "project_id": "proj-2"}, project_id="proj-1")
        assert queue.empty()
    finally:
        await bus.unsubscribe_all(queue)
