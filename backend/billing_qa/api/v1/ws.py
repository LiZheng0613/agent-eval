"""任务实时进度 WebSocket。"""

from __future__ import annotations

import asyncio
from datetime import datetime

from fastapi import APIRouter, HTTPException, Query, WebSocket, WebSocketDisconnect
from sqlalchemy import func, select

from billing_qa.core.event_bus import event_bus
from billing_qa.core.logging import get_logger
from billing_qa.core.security import decode_access_token, resolve_token_user
from billing_qa.db.session import SessionLocal
from billing_qa.models.execution import ExecutionRecord, TurnTrace
from billing_qa.models.task import BatchTask
from billing_qa.schemas.task import ExecutionProgressEvent, TaskProgressEvent
from billing_qa.services.engine.metrics import compute_task_metrics
from billing_qa.services.engine.scheduler import scheduler

logger = get_logger(__name__)
router = APIRouter(tags=["实时推送"])


async def _initial_event(task_id: int) -> dict | None:
    async with SessionLocal() as db:
        # 每次建立 WS 连接都会执行初始快照：只取事件与指标计算所需的列，
        # 避免整行加载 summary/case_ids 等大 JSON（ALL_ACTIVE 任务可达数十 KB）。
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
                    BatchTask.schedule_source_id,
                    BatchTask.round_index,
                    BatchTask.repeat_rounds,
                    BatchTask.schedule_active,
                    BatchTask.next_run_at,
                    BatchTask.last_run_at,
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
            retrying_cases=await scheduler.retrying_case_ids_db(task.id),
            schedule_source_id=task.schedule_source_id,
            round_index=task.round_index,
            repeat_rounds=task.repeat_rounds,
            schedule_active=task.schedule_active,
            next_run_at=task.next_run_at,
            last_run_at=task.last_run_at,
            message=task.error_message,
            timestamp=datetime.now(),
        )
        return event.model_dump(mode="json")


async def _revalidate_token(token: str | None) -> bool:
    """长连接低频复核：账号禁用 / 顶号后主动断开；DB 抖动时保留连接。"""
    try:
        await resolve_token_user(decode_access_token(token or ""))
        return True
    except HTTPException:
        return False
    except Exception:
        logger.debug("WS token 复核异常，保留连接", exc_info=True)
        return True


@router.websocket("/ws/tasks")
async def task_list_socket(
    websocket: WebSocket, token: str | None = Query(default=None)
) -> None:
    """批量任务列表实时事件流：一条连接接收所有任务的状态/进度。"""
    try:
        # 与 REST 同一套校验：不只解码 JWT，还要确认账号仍可用且
        # token_version 未被顶号 / 禁用 / 改角色刷新，防止长连接绕过。
        await resolve_token_user(decode_access_token(token or ""))
    except HTTPException:
        await websocket.close(code=4401)
        return

    await websocket.accept()
    queue = await event_bus.subscribe_all()
    auth_checks = 0
    try:
        while True:
            try:
                event = await asyncio.wait_for(queue.get(), timeout=20)
            except TimeoutError:
                auth_checks += 1
                if auth_checks % 3 == 0 and not await _revalidate_token(token):
                    await websocket.close(code=4401)
                    return
                await websocket.send_json(
                    {"type": "ping", "timestamp": datetime.now().isoformat()}
                )
                continue
            await websocket.send_json(event)
    except WebSocketDisconnect:
        logger.debug("任务列表 WS 客户端断开")
    except Exception as exc:
        logger.debug("任务列表 WS 会话结束: %s", exc)
    finally:
        await event_bus.unsubscribe_all(queue)


@router.websocket("/ws/tasks/{task_id}")
async def task_progress_socket(
    websocket: WebSocket,
    task_id: int,
    token: str | None = Query(default=None),
) -> None:
    try:
        # 同 REST 的完整校验（账号状态 / token_version），防长连接绕过。
        await resolve_token_user(decode_access_token(token or ""))
    except HTTPException:
        await websocket.close(code=4401)
        return

    initial = await _initial_event(task_id)
    if initial is None:
        await websocket.close(code=4404)
        return

    await websocket.accept()
    queue = await event_bus.subscribe(task_id)
    auth_checks = 0
    try:
        await websocket.send_json(initial)
        while True:
            try:
                event = await asyncio.wait_for(queue.get(), timeout=20)
            except TimeoutError:
                auth_checks += 1
                if auth_checks % 3 == 0 and not await _revalidate_token(token):
                    await websocket.close(code=4401)
                    return
                await websocket.send_json(
                    {"type": "ping", "task_id": task_id, "timestamp": datetime.now().isoformat()}
                )
                continue
            await websocket.send_json(event)
    except WebSocketDisconnect:
        logger.debug("WS 客户端断开 task=%s", task_id)
    except Exception as exc:
        logger.debug("WS 会话结束 task=%s: %s", task_id, exc)
    finally:
        await event_bus.unsubscribe(task_id, queue)


@router.websocket("/ws/executions/{execution_id}")
async def execution_progress_socket(
    websocket: WebSocket,
    execution_id: int,
    token: str | None = Query(default=None),
) -> None:
    """单笔执行详情实时事件流。

    建连后先发快照用于对账断线期间漏掉的轮次；执行过程中推送阶段提示与
    轮次增量，前端直接追加，不再为每一轮重拉整份执行详情。终态事件只携带
    结果摘要，详情页随后做一次最终对账补齐裁判 / 自检等大字段。
    """
    try:
        # 同 REST 的完整校验（账号状态 / token_version），防长连接绕过。
        user = await resolve_token_user(decode_access_token(token or ""))
    except HTTPException:
        await websocket.close(code=4401)
        return
    # 与 REST 的 execution:read 模块权限同口径，避免只读长连接绕过授权。
    if "execution:read" not in user.permissions:
        await websocket.close(code=4403)
        return

    await websocket.accept()
    queue = await event_bus.subscribe_execution(execution_id)
    try:
        # 先订阅再查快照：查询期间产生的事件会进入队列，避免漏掉轮次。
        async with SessionLocal() as db:
            row = (
                await db.execute(
                    select(
                        ExecutionRecord.status,
                        ExecutionRecord.turns_used,
                        ExecutionRecord.max_turns,
                    ).where(ExecutionRecord.id == execution_id)
                )
            ).one_or_none()
            if row is None:
                await websocket.close(code=4404)
                return
            turn_count = int(
                await db.scalar(
                    select(func.count(TurnTrace.id)).where(
                        TurnTrace.execution_id == execution_id
                    )
                )
                or 0
            )
        snapshot = ExecutionProgressEvent(
            type="snapshot",
            execution_id=execution_id,
            status=row.status,
            turns_used=max(int(row.turns_used or 0), turn_count),
            max_turns=row.max_turns,
            turn_count=turn_count,
            timestamp=datetime.now(),
        )
        await websocket.send_json(snapshot.model_dump(mode="json", exclude_none=True))
        # 建连时执行已经结束（打开页面与建连之间恰好完成）：发完快照就断开，
        # 不保留一条永远不会有事件的空闲连接。
        if snapshot.status not in {"PENDING", "RUNNING"}:
            await websocket.close()
            return
        auth_checks = 0
        while True:
            try:
                event = await asyncio.wait_for(queue.get(), timeout=20)
            except TimeoutError:
                auth_checks += 1
                if auth_checks % 3 == 0 and not await _revalidate_token(token):
                    await websocket.close(code=4401)
                    return
                await websocket.send_json(
                    {
                        "type": "ping",
                        "execution_id": execution_id,
                        "timestamp": datetime.now().isoformat(),
                    }
                )
                continue
            await websocket.send_json(event)
            # 终态事件发完即断开：即使客户端没收到这一帧，重连后的 snapshot
            # 也会让页面补齐终态，避免长连接一直停在「执行中」。
            if event.get("type") == "status":
                await websocket.close()
                break
    except WebSocketDisconnect:
        logger.debug("执行详情 WS 客户端断开 execution=%s", execution_id)
    except Exception as exc:
        logger.debug("执行详情 WS 会话结束 execution=%s: %s", execution_id, exc)
    finally:
        await event_bus.unsubscribe_execution(execution_id, queue)
