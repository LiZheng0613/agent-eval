"""任务实时进度 WebSocket。"""

from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime

from fastapi import APIRouter, HTTPException, Query, WebSocket, WebSocketDisconnect
from sqlalchemy import select

from billing_qa.core.event_bus import event_bus
from billing_qa.core.logging import get_logger
from billing_qa.core.permissions import PermissionCode
from billing_qa.core.security import decode_access_token, resolve_token_user
from billing_qa.db.session import SessionLocal
from billing_qa.models.task import BatchTask
from billing_qa.schemas.task import TaskProgressEvent
from billing_qa.services.engine.metrics import compute_task_metrics
from billing_qa.services.engine.scheduler import scheduler

logger = get_logger(__name__)
router = APIRouter(tags=["实时推送"])


async def _authenticate_ws(token: str | None) -> tuple[dict, int]:
    """校验 WS 连接的 JWT、账号状态与 task:read 权限；返回 (payload, close_code=0)。"""
    try:
        payload = decode_access_token(token or "")
        user = await resolve_token_user(payload)
    except HTTPException:
        return {}, 4401
    if not user.is_admin and PermissionCode.TASK_READ.value not in user.permissions:
        return {}, 4403
    return payload, 0


async def _revalidate_ws(payload: dict) -> bool:
    """长连接心跳期间复验账号状态 / token_version / 权限，防停用/顶号绕过。"""
    try:
        user = await resolve_token_user(payload)
    except HTTPException:
        return False
    return user.is_admin or PermissionCode.TASK_READ.value in user.permissions


async def _drain_client_disconnect(websocket: WebSocket) -> None:
    """监听客户端帧以便及时感知断开（而不是等 20s 心跳超时）。"""
    try:
        while True:
            await websocket.receive()
    except (WebSocketDisconnect, RuntimeError):
        return


async def _initial_event(task_id: int) -> dict | None:
    async with SessionLocal() as db:
        task = (
            await db.execute(
                select(
                    BatchTask.id,
                    BatchTask.status,
                    BatchTask.control_state,
                    BatchTask.error_message,
                    BatchTask.total_cases,
                    BatchTask.case_ids,
                    BatchTask.started_at,
                    BatchTask.created_at,
                    BatchTask.finished_at,
                ).where(BatchTask.id == task_id)
            )
        ).one_or_none()
        if task is None:
            return None
        metrics = await compute_task_metrics(db, task)
        event = TaskProgressEvent(
            type="snapshot",
            task_id=task.id,
            status=task.status,
            control_state=task.control_state,
            progress=metrics.progress,
            finished_cases=metrics.finished_cases,
            total_cases=metrics.total_cases,
            pass_count=metrics.status_distribution.PASS,
            fail_count=metrics.status_distribution.FAIL
            + metrics.status_distribution.REPETITION_ABORT,
            error_count=metrics.status_distribution.ERROR,
            max_turns_count=metrics.status_distribution.MAX_TURNS_EXCEEDED,
            metrics=metrics,
            retrying_cases=scheduler.retrying_case_ids(task.id),
            message=task.error_message,
            timestamp=datetime.now(),
        )
        return event.model_dump(mode="json")


@router.websocket("/ws/tasks")
async def task_list_socket(
    websocket: WebSocket, token: str | None = Query(default=None)
) -> None:
    """批量任务列表实时事件流：一条连接接收所有任务的状态/进度。"""
    payload, error_code = await _authenticate_ws(token)
    if error_code:
        # 先 accept 再以自定义关闭码关闭，确保浏览器收到精确的 4401/4403 而不是 1006
        await websocket.accept()
        await websocket.close(code=error_code)
        return

    await websocket.accept()
    queue = await event_bus.subscribe_all()
    reader = asyncio.create_task(_drain_client_disconnect(websocket))
    try:
        while not reader.done():
            get_task = asyncio.create_task(queue.get())
            done, _ = await asyncio.wait(
                {get_task, reader}, timeout=20, return_when=asyncio.FIRST_COMPLETED
            )
            if reader in done:
                get_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await get_task
                break
            if get_task in done:
                event = get_task.result()
                await websocket.send_json(event)
            else:
                get_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await get_task
                if not await _revalidate_ws(payload):
                    await websocket.close(code=4401)
                    break
                await websocket.send_json(
                    {"type": "ping", "timestamp": datetime.now().isoformat()}
                )
    except WebSocketDisconnect:
        logger.debug("任务列表 WS 客户端断开")
    except Exception as exc:
        logger.debug("任务列表 WS 会话结束: %s", exc)
    finally:
        reader.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await reader
        await event_bus.unsubscribe_all(queue)


@router.websocket("/ws/tasks/{task_id}")
async def task_progress_socket(
    websocket: WebSocket,
    task_id: int,
    token: str | None = Query(default=None),
) -> None:
    payload, error_code = await _authenticate_ws(token)
    if error_code:
        await websocket.accept()
        await websocket.close(code=error_code)
        return

    # 先订阅再查初始快照，彻底消除「查完快照到完成订阅之间终态事件丢失」的竞态
    queue = await event_bus.subscribe(task_id)
    try:
        initial = await _initial_event(task_id)
        if initial is None:
            await websocket.accept()
            await websocket.close(code=4404)
            return

        await websocket.accept()
        await websocket.send_json(initial)
        reader = asyncio.create_task(_drain_client_disconnect(websocket))
        try:
            while not reader.done():
                get_task = asyncio.create_task(queue.get())
                done, _ = await asyncio.wait(
                    {get_task, reader}, timeout=20, return_when=asyncio.FIRST_COMPLETED
                )
                if reader in done:
                    get_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await get_task
                    break
                if get_task in done:
                    event = get_task.result()
                    await websocket.send_json(event)
                else:
                    get_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await get_task
                    if not await _revalidate_ws(payload):
                        await websocket.close(code=4401)
                        break
                    await websocket.send_json(
                        {
                            "type": "ping",
                            "task_id": task_id,
                            "timestamp": datetime.now().isoformat(),
                        }
                    )
        finally:
            reader.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await reader
    except WebSocketDisconnect:
        logger.debug("WS 客户端断开 task=%s", task_id)
    except Exception as exc:
        logger.debug("WS 会话结束 task=%s: %s", task_id, exc)
    finally:
        await event_bus.unsubscribe(task_id, queue)
