"""任务与执行实时进度 WebSocket。"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Iterable
from datetime import datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Query, WebSocket, WebSocketDisconnect
from sqlalchemy import func, select

from billing_qa.core.context import CurrentUser
from billing_qa.core.control_store import control_store
from billing_qa.core.event_bus import event_bus
from billing_qa.core.logging import get_logger
from billing_qa.core.permissions import PermissionCode
from billing_qa.core.security import decode_access_token, resolve_token_user
from billing_qa.db.session import SessionLocal, open_bypass_session, open_scoped_session
from billing_qa.models.execution import ExecutionRecord, TurnTrace
from billing_qa.models.task import BatchTask
from billing_qa.schemas.task import ExecutionProgressEvent, TaskProgressEvent
from billing_qa.services.engine.metrics import compute_task_metrics
from billing_qa.services.engine.scheduler import scheduler

logger = get_logger(__name__)
router = APIRouter(tags=["实时推送"])

_REVALIDATE_INTERVAL_SECONDS = 20.0
_TASK_WS_PERMS = (PermissionCode.TASK_READ.value,)
_EXECUTION_WS_PERMS = (
    PermissionCode.EXECUTION_READ.value,
    PermissionCode.EXECUTION_RETRY.value,
    PermissionCode.EXECUTION_ANNOTATE.value,
)


async def _resolve_ws_token(token: str | None, ticket: str | None) -> str | None:
    """P2-11：优先用一次性票据兑换 JWT（票据消费即失效），过渡期仍兼容直接传 token。"""
    if ticket:
        exchanged = await control_store.consume_ws_ticket(ticket)
        if exchanged:
            return exchanged
        # 提供了票据但无效：按无效凭证处理，不回退到 query token（避免降级绕过）
        return None
    return token


async def _authenticate_ws(
    token: str | None,
) -> tuple[dict, int, CurrentUser | None]:
    """校验 WS 连接的 JWT、账号状态与 token_version；返回 (payload, close_code, user)。

    平台级权限不在此处校验：纯项目成员应在绑定项目后再按项目角色授权。
    """
    try:
        payload = decode_access_token(token or "")
        user = await resolve_token_user(payload)
    except HTTPException:
        return {}, 4401, None
    return payload, 0, user


async def _authorize_ws_project(
    user: CurrentUser, project_id: int, required_any: Iterable[str]
) -> tuple[int, Any | None]:
    """在独立会话中解析项目权限；返回 (0, ProjectInfo) 或 (关闭码, None)。"""
    from billing_qa.core.project_scope import resolve_project_for_user

    try:
        async with SessionLocal() as db:
            resolution = await resolve_project_for_user(
                db,
                user,
                project_id_header=str(project_id),
                allow_default=False,
            )
    except HTTPException as exc:
        return (4403 if exc.status_code in {403, 400, 404} else 4401), None
    if not (set(required_any) & resolution.permissions):
        return 4403, None
    return 0, resolution.project


async def _revalidate_ws(
    payload: dict, project_id: int, required_any: Iterable[str]
) -> bool:
    """周期复验账号状态 / token_version / JTI / 项目成员与角色（fail-closed）。"""
    try:
        user = await resolve_token_user(payload)
    except Exception:
        return False
    code, _project = await _authorize_ws_project(user, project_id, required_any)
    return code == 0


async def _drain_client_disconnect(websocket: WebSocket) -> None:
    """监听客户端帧以便及时感知断开（而不是等 20s 心跳超时）。"""
    try:
        while True:
            await websocket.receive()
    except (WebSocketDisconnect, RuntimeError):
        return


async def _initial_event(
    task_id: int, project_id: int, domain_id: int | None
) -> dict | None:
    async with open_scoped_session(project_id, domain_id=domain_id) as db:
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
            retrying_cases=await scheduler.retrying_case_ids_db(task.id, db=db),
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


@router.websocket("/ws/tasks")
async def task_list_socket(
    websocket: WebSocket,
    token: str | None = Query(default=None),
    ticket: str | None = Query(default=None),
    project_id: int | None = Query(default=None),
) -> None:
    """批量任务列表实时事件流：按项目隔离。"""
    payload, error_code, user = await _authenticate_ws(await _resolve_ws_token(token, ticket))
    if error_code:
        # 先 accept 再以自定义关闭码关闭，确保浏览器收到精确的 4401/4403 而不是 1006
        await websocket.accept()
        await websocket.close(code=error_code)
        return
    if project_id is None or user is None:
        await websocket.accept()
        await websocket.close(code=4403)
        return
    auth_code, _project = await _authorize_ws_project(
        user, project_id, _TASK_WS_PERMS
    )
    if auth_code:
        await websocket.accept()
        await websocket.close(code=auth_code)
        return

    await websocket.accept()
    queue = await event_bus.subscribe_project(project_id)
    reader = asyncio.create_task(_drain_client_disconnect(websocket))
    last_revalidated = time.monotonic()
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
            now_mono = time.monotonic()
            if get_task in done:
                event = get_task.result()
                if now_mono - last_revalidated >= _REVALIDATE_INTERVAL_SECONDS:
                    last_revalidated = now_mono
                    if not await _revalidate_ws(payload, project_id, _TASK_WS_PERMS):
                        await websocket.close(code=4401)
                        break
                await websocket.send_json(event)
            else:
                get_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await get_task
                last_revalidated = now_mono
                if not await _revalidate_ws(payload, project_id, _TASK_WS_PERMS):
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
    ticket: str | None = Query(default=None),
) -> None:
    payload, error_code, user = await _authenticate_ws(await _resolve_ws_token(token, ticket))
    if error_code:
        await websocket.accept()
        await websocket.close(code=error_code)
        return

    async with open_bypass_session() as db:
        owner_project_id = await db.scalar(
            select(BatchTask.project_id).where(BatchTask.id == task_id)
        )
    if owner_project_id is None or user is None:
        await websocket.accept()
        await websocket.close(code=4403)
        return
    auth_code, project = await _authorize_ws_project(
        user, int(owner_project_id), _TASK_WS_PERMS
    )
    if auth_code or project is None:
        await websocket.accept()
        await websocket.close(code=auth_code or 4403)
        return

    # 先订阅再查初始快照，彻底消除「查完快照到完成订阅之间终态事件丢失」的竞态
    queue = await event_bus.subscribe(task_id)
    try:
        initial = await _initial_event(task_id, project.id, project.domain_id)
        if initial is None:
            await websocket.accept()
            await websocket.close(code=4404)
            return

        await websocket.accept()
        await websocket.send_json(initial)
        reader = asyncio.create_task(_drain_client_disconnect(websocket))
        last_revalidated = time.monotonic()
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
                now_mono = time.monotonic()
                if get_task in done:
                    event = get_task.result()
                    if now_mono - last_revalidated >= _REVALIDATE_INTERVAL_SECONDS:
                        last_revalidated = now_mono
                        if not await _revalidate_ws(
                            payload, project.id, _TASK_WS_PERMS
                        ):
                            await websocket.close(code=4401)
                            break
                    await websocket.send_json(event)
                else:
                    get_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await get_task
                    last_revalidated = now_mono
                    if not await _revalidate_ws(payload, project.id, _TASK_WS_PERMS):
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


@router.websocket("/ws/executions/{execution_id}")
async def execution_progress_socket(
    websocket: WebSocket,
    execution_id: int,
    token: str | None = Query(default=None),
    ticket: str | None = Query(default=None),
) -> None:
    """单笔执行详情实时事件流。

    建连后先发快照用于对账断线期间漏掉的轮次；执行过程中推送阶段提示与
    轮次增量，前端直接追加，不再为每一轮重拉整份执行详情。终态事件只携带
    结果摘要，详情页随后做一次最终对账补齐裁判 / 自检等大字段。
    """
    payload, error_code, user = await _authenticate_ws(await _resolve_ws_token(token, ticket))
    if error_code:
        # 先 accept 再关闭，确保浏览器收到精确 4401/4403 而不是 1006
        await websocket.accept()
        await websocket.close(code=error_code)
        return

    async with open_bypass_session() as db:
        owner_project_id = await db.scalar(
            select(ExecutionRecord.project_id).where(ExecutionRecord.id == execution_id)
        )
    if owner_project_id is None or user is None:
        await websocket.accept()
        await websocket.close(code=4403)
        return
    auth_code, project = await _authorize_ws_project(
        user, int(owner_project_id), _EXECUTION_WS_PERMS
    )
    if auth_code or project is None:
        await websocket.accept()
        await websocket.close(code=auth_code or 4403)
        return

    queue = await event_bus.subscribe_execution(execution_id)
    try:
        # 先订阅再查快照：查询期间产生的事件会进入队列，避免漏掉轮次。
        async with open_scoped_session(
            project.id, domain_id=project.domain_id
        ) as db:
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
                await websocket.accept()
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
        await websocket.accept()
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
        if snapshot.status not in {"QUEUED", "PENDING", "RUNNING"}:
            await websocket.close()
            return
        reader = asyncio.create_task(_drain_client_disconnect(websocket))
        last_revalidated = time.monotonic()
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
                now_mono = time.monotonic()
                if get_task in done:
                    event = get_task.result()
                    if now_mono - last_revalidated >= _REVALIDATE_INTERVAL_SECONDS:
                        last_revalidated = now_mono
                        if not await _revalidate_ws(
                            payload, project.id, _EXECUTION_WS_PERMS
                        ):
                            await websocket.close(code=4401)
                            break
                    await websocket.send_json(event)
                    # 终态事件发完即断开：即使客户端没收到这一帧，重连后的 snapshot
                    # 也会让页面补齐终态，避免长连接一直停在「执行中」。
                    if event.get("type") == "status":
                        await websocket.close()
                        break
                else:
                    get_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await get_task
                    last_revalidated = now_mono
                    if not await _revalidate_ws(
                        payload, project.id, _EXECUTION_WS_PERMS
                    ):
                        await websocket.close(code=4401)
                        break
                    await websocket.send_json(
                        {
                            "type": "ping",
                            "execution_id": execution_id,
                            "timestamp": datetime.now().isoformat(),
                        }
                    )
        finally:
            reader.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await reader
    except WebSocketDisconnect:
        logger.debug("执行详情 WS 客户端断开 execution=%s", execution_id)
    except Exception as exc:
        logger.debug("执行详情 WS 会话结束 execution=%s: %s", execution_id, exc)
    finally:
        await event_bus.unsubscribe_execution(execution_id, queue)
