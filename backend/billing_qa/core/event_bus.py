"""任务 / 执行事件总线：进程内订阅 + Redis 跨实例广播。

单机默认保持进程内零依赖；Redis 可用时自动增加跨实例 Pub/Sub 扇出，
保证 API 与调度器部署在不同实例时 WebSocket 仍能收到对方的事件。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from collections import defaultdict
from typing import Any

import redis.asyncio as aioredis

from billing_qa.core.config import settings
from billing_qa.core.logging import get_logger

logger = get_logger(__name__)


class EventBus:
    #: ARCH-005 §6.2.2：断线重连指数退避（2s → 4s → ... 上限 30s）。
    RECONNECT_INITIAL_SECONDS = 2.0
    RECONNECT_MAX_SECONDS = 30.0

    def __init__(self) -> None:
        self._subscribers: dict[int, set[asyncio.Queue[dict[str, Any]]]] = defaultdict(set)
        # 全量订阅：批量任务列表页只建一条连接即可接收所有任务事件
        self._all_subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        # 单笔执行订阅：执行详情页只关心当前执行的轮次/状态变化
        self._execution_subscribers: dict[int, set[asyncio.Queue[dict[str, Any]]]] = defaultdict(set)
        # ARCH-007：按 user_id 索引的个人通知订阅（/ws/notifications）
        self._notification_subscribers: dict[int, set[asyncio.Queue[dict[str, Any]]]] = defaultdict(set)
        # 队列 → 订阅项目（None 表示不过滤）
        self._queue_projects: dict[asyncio.Queue[dict[str, Any]], int | None] = {}
        self._lock = asyncio.Lock()
        # 跨实例广播：origin 用于忽略 Redis 回环到本实例的消息
        self._instance_id = uuid.uuid4().hex
        self._redis: aioredis.Redis | None = None
        self._listener: asyncio.Task[None] | None = None
        self._reconnect_task: asyncio.Task[None] | None = None
        self._reconnect_attempts = 0
        self._subscribed = asyncio.Event()
        self._stopping = False
        self._started = False

    @property
    def remote_enabled(self) -> bool:
        """当前是否已启用 Redis 跨实例广播。"""
        return self._redis is not None

    # ------------------------------------------------------------------ #
    # Redis 跨实例广播
    # ------------------------------------------------------------------ #
    @property
    def _channel(self) -> str:
        return f"{settings.redis_key_prefix}events"

    async def start(self) -> None:
        """连接 Redis 并启动跨实例事件监听；启动失败由后台退避重连自愈。

        ARCH-005 §6.2.2：K8s 中 api Pod 可能先于 valkey Pod 就绪，启动期间
        连不上不再永久降级——后台按 2s → 30s 指数退避重连，恢复后自动重建
        Pub/Sub 订阅并置 ``remote_enabled=True``。
        """
        if self._started:
            return
        self._started = True
        self._stopping = False
        client = await self._connect_once()
        if client is None:
            self._schedule_reconnect()
            return
        await self._activate(client)

    async def _connect_once(self) -> aioredis.Redis | None:
        client: aioredis.Redis | None = None
        try:
            client = aioredis.from_url(
                settings.redis_url,
                decode_responses=True,
                socket_connect_timeout=3.0,
                health_check_interval=30,
            )
            await client.ping()
            return client
        except Exception as exc:
            self._reconnect_attempts += 1
            if client is not None:
                with contextlib.suppress(Exception):
                    await client.aclose()
            logger.warning(
                "事件总线 Redis 不可用（第 %d 次），保持进程内广播并后台重连: %s",
                self._reconnect_attempts,
                exc,
            )
            return None

    async def _activate(self, client: aioredis.Redis) -> None:
        """接入可用客户端并重建 Pub/Sub 订阅监听。"""
        self._redis = client
        self._subscribed.clear()
        self._listener = asyncio.create_task(self._listen())
        try:
            # 等首次订阅完成，避免刚启动时发出的消息被漏掉。
            await asyncio.wait_for(self._subscribed.wait(), timeout=2)
        except TimeoutError:
            logger.warning("事件总线 Redis 订阅等待超时，继续后台重试")
        self._reconnect_attempts = 0
        logger.info("事件总线 Redis 广播已启用: %s", self._channel)

    def _schedule_reconnect(self) -> None:
        if self._stopping:
            return
        if self._reconnect_task is not None and not self._reconnect_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._reconnect_task = loop.create_task(self._reconnect_loop())

    async def _reconnect_loop(self) -> None:
        delay = self.RECONNECT_INITIAL_SECONDS
        while not self._stopping and self._redis is None:
            await asyncio.sleep(delay)
            delay = min(delay * 2, self.RECONNECT_MAX_SECONDS)
            if self._stopping:
                return
            client = await self._connect_once()
            if client is None:
                continue
            await self._activate(client)
            self._reconnect_task = None
            return

    async def stop(self) -> None:
        self._stopping = True
        self._subscribed.clear()
        reconnect = self._reconnect_task
        self._reconnect_task = None
        if reconnect is not None:
            reconnect.cancel()
            await asyncio.gather(reconnect, return_exceptions=True)
        listener = self._listener
        self._listener = None
        if listener is not None:
            listener.cancel()
            await asyncio.gather(listener, return_exceptions=True)
        if self._redis is not None:
            with contextlib.suppress(Exception):
                await self._redis.aclose()
            self._redis = None
        self._started = False

    async def _listen(self) -> None:
        while not self._stopping:
            client = self._redis
            if client is None:
                return
            try:
                async with client.pubsub() as pubsub:
                    await pubsub.subscribe(self._channel)
                    self._subscribed.set()
                    async for message in pubsub.listen():
                        if self._stopping:
                            return
                        if message.get("type") != "message":
                            continue
                        try:
                            envelope = json.loads(message.get("data") or "{}")
                        except (TypeError, ValueError):
                            continue
                        if envelope.get("origin") == self._instance_id:
                            continue
                        kind = envelope.get("kind")
                        key = envelope.get("key")
                        event = envelope.get("event")
                        if not isinstance(key, int) or not isinstance(event, dict):
                            continue
                        await self._dispatch(kind, key, event)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if self._stopping:
                    return
                logger.warning("事件总线 Redis 订阅异常，转入后台指数退避重连: %s", exc)
                self._redis = None
                with contextlib.suppress(Exception):
                    await client.aclose()
                self._schedule_reconnect()
                return

    async def _publish_remote(self, kind: str, key: int, event: dict[str, Any]) -> None:
        client = self._redis
        if client is None:
            return
        try:
            await asyncio.wait_for(
                client.publish(
                    self._channel,
                    json.dumps(
                        {
                            "origin": self._instance_id,
                            "kind": kind,
                            "key": key,
                            "event": event,
                        },
                        ensure_ascii=False,
                    ),
                ),
                timeout=3.0,
            )
        except Exception as exc:
            logger.debug("事件总线 Redis 发布失败 kind=%s key=%s: %s", kind, key, exc)

    async def _dispatch(self, kind: Any, key: int, event: dict[str, Any]) -> None:
        if kind == "task":
            await self._deliver_task(key, event)
        elif kind == "execution":
            await self._deliver_execution(key, event)
        elif kind == "notification":
            await self._deliver_notification(key, event)

    # ------------------------------------------------------------------ #
    # 订阅管理
    # ------------------------------------------------------------------ #
    async def subscribe(self, task_id: int) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=200)
        async with self._lock:
            self._subscribers[task_id].add(queue)
        return queue

    async def unsubscribe(self, task_id: int, queue: asyncio.Queue[dict[str, Any]]) -> None:
        async with self._lock:
            subscribers = self._subscribers.get(task_id)
            if subscribers is not None:
                subscribers.discard(queue)
                if not subscribers:
                    self._subscribers.pop(task_id, None)

    async def subscribe_all(self) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=500)
        async with self._lock:
            self._all_subscribers.add(queue)
        return queue

    async def subscribe_project(self, project_id: int) -> asyncio.Queue[dict[str, Any]]:
        """按项目订阅批量任务事件；只转发 payload.project_id 匹配的消息。"""
        queue = await self.subscribe_all()
        self._queue_projects[queue] = project_id
        return queue

    async def unsubscribe_all(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        async with self._lock:
            self._all_subscribers.discard(queue)
            self._queue_projects.pop(queue, None)

    async def subscribe_execution(
        self, execution_id: int
    ) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=100)
        async with self._lock:
            self._execution_subscribers[execution_id].add(queue)
        return queue

    async def unsubscribe_execution(
        self, execution_id: int, queue: asyncio.Queue[dict[str, Any]]
    ) -> None:
        async with self._lock:
            subscribers = self._execution_subscribers.get(execution_id)
            if subscribers is not None:
                subscribers.discard(queue)
                if not subscribers:
                    self._execution_subscribers.pop(execution_id, None)

    # ------------------------------------------------------------------ #
    # ARCH-007：个人通知订阅（按 user_id）
    # ------------------------------------------------------------------ #
    async def subscribe_notifications(
        self, user_id: int
    ) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=200)
        async with self._lock:
            self._notification_subscribers[int(user_id)].add(queue)
        return queue

    async def unsubscribe_notifications(
        self, user_id: int, queue: asyncio.Queue[dict[str, Any]]
    ) -> None:
        async with self._lock:
            subscribers = self._notification_subscribers.get(int(user_id))
            if subscribers is not None:
                subscribers.discard(queue)
                if not subscribers:
                    self._notification_subscribers.pop(int(user_id), None)

    def notification_subscriber_count(self, user_id: int) -> int:
        return len(self._notification_subscribers.get(int(user_id), ()))

    # ------------------------------------------------------------------ #
    # 发布
    # ------------------------------------------------------------------ #
    async def _deliver_task(self, task_id: int, event: dict[str, Any]) -> None:
        async with self._lock:
            queues = [*self._subscribers.get(task_id, ()), *self._all_subscribers]
        for queue in queues:
            allowed_project = self._queue_projects.get(queue)
            if allowed_project is not None and event.get("project_id") != allowed_project:
                continue
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                # 淘汰最旧事件以确保最新进度与终态 status 事件永不丢失
                with contextlib.suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
                try:
                    queue.put_nowait(event)
                except asyncio.QueueFull:
                    logger.debug("WS 队列仍满，丢弃一条事件 task=%s", task_id)

    async def _deliver_execution(self, execution_id: int, event: dict[str, Any]) -> None:
        async with self._lock:
            queues = list(self._execution_subscribers.get(execution_id, ()))
        terminal = event.get("type") == "status"
        for queue in queues:
            try:
                queue.put_nowait(event)
                continue
            except asyncio.QueueFull:
                if not terminal:
                    logger.debug(
                        "执行 WS 队列已满，丢弃一条事件 execution=%s", execution_id
                    )
                    continue
            # 终态事件优先：清空积压的轮次/阶段事件，确保客户端能收到终态并做最终对账。
            while True:
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                logger.debug(
                    "执行 WS 队列已满，终态事件仍无法入队 execution=%s", execution_id
                )

    async def _deliver_notification(
        self, user_id: int, event: dict[str, Any]
    ) -> None:
        async with self._lock:
            queues = list(self._notification_subscribers.get(int(user_id), ()))
        for queue in queues:
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                # 通知帧优先级高于进度帧：淘汰最旧一条，保证最新告警不丢。
                with contextlib.suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
                try:
                    queue.put_nowait(event)
                except asyncio.QueueFull:
                    logger.debug(
                        "通知 WS 队列仍满，丢弃一条通知 user=%s", user_id
                    )

    async def publish_notification(
        self, user_id: int, event: dict[str, Any]
    ) -> None:
        """推送个人通知：本地投递 + Redis 跨实例广播。"""
        await self._deliver_notification(int(user_id), event)
        await self._publish_remote("notification", int(user_id), event)

    async def publish_execution(
        self, execution_id: int, event: dict[str, Any], project_id: int | None = None
    ) -> None:
        """推送单笔执行事件：本地投递 + Redis 跨实例广播。"""
        _stamp_project(event, project_id)
        await self._deliver_execution(execution_id, event)
        await self._publish_remote("execution", execution_id, event)

    async def publish(
        self, task_id: int, event: dict[str, Any], project_id: int | None = None
    ) -> None:
        """推送任务事件：本地投递 + Redis 跨实例广播。"""
        _stamp_project(event, project_id)
        await self._deliver_task(task_id, event)
        await self._publish_remote("task", task_id, event)

    def subscriber_count(self, task_id: int) -> int:
        return len(self._subscribers.get(task_id, ()))


def _stamp_project(event: dict[str, Any], project_id: int | None) -> None:
    """用发布方传入的 project_id 覆盖事件中的空值（P1-06）。

    ``TaskProgressEvent.model_dump()`` 默认带 ``project_id=None``，旧的 ``setdefault``
    不会覆盖已有的 None，导致按项目订阅的 WS 监听器把事件全部过滤掉。
    """
    if project_id is not None and not event.get("project_id"):
        event["project_id"] = project_id


event_bus = EventBus()
