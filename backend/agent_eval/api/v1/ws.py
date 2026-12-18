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

from agent_eval.core.config import settings
from agent_eval.core.context import CurrentUser
from agent_eval.core.control_store import control_store
from agent_eval.core.event_bus import event_bus
from agent_eval.core.logging import get_logger
from agent_eval.core.permissions import PermissionCode
from agent_eval.core.security import (
    _load_pat_user,
    decode_access_token,
    resolve_token_user,
)
from agent_eval.db.session import SessionLocal, open_bypass_session, open_scoped_session
from agent_eval.models.execution import ExecutionRecord, TurnTrace
from agent_eval.models.notification import (
    NotificationDelivery,
    NotificationEvent,
    NotificationPreference,
)
from agent_eval.models.task import BatchTask
from agent_eval.schemas.task import ExecutionProgressEvent, TaskProgressEvent
from agent_eval.services.engine.metrics import compute_task_metrics
from agent_eval.services.engine.scheduler import scheduler
from agent_eval.services.notifications.dispatcher import (
    delivery_frame,
    resolve_inbox_delivery,
)
from agent_eval.services.notifications.pat_scope import (
    notification_pat_condition,
    pat_notification_project_ids,
)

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
    """P2-11：优先用一次性票据兑换 JWT（票据消费即失效）。

    AUDIT-043：生产环境拒绝 ``?token=`` 明文 JWT（会进入反向代理访问日志），
    必须使用一次性 ``?ticket=`` 或标准 Authorization 头；开发环境保留兼容。
    """
    if ticket:
        exchanged = await control_store.consume_ws_ticket(ticket)
        if exchanged:
            return exchanged
        # 提供了票据但无效：按无效凭证处理，不回退到 query token（避免降级绕过）
        return None
    if token and settings.is_production:
        logger.warning("生产环境拒绝 WS query 明文 token，请改用一次性 ws-ticket")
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
    from agent_eval.core.project_scope import resolve_project_for_user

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

# --------------------------------------------------------------------------- #
# ARCH-007：个人通知 WebSocket（浏览器 ws-ticket + 外部助手 PAT 双模鉴权）
# --------------------------------------------------------------------------- #
_PAT_PREFIXES = ("ae_pat_", "ae_adm_")


def _notification_permitted(user: CurrentUser) -> bool:
    code = PermissionCode.NOTIFICATION_READ.value
    if code in user.permissions or code in user.platform_permissions:
        return True
    scopes = user.token_scopes or frozenset()
    if code in scopes:
        return True
    return any(scope.endswith(":*") and code.startswith(scope[:-1]) for scope in scopes)


async def _resolve_notification_ws_user(
    websocket: WebSocket,
    token: str | None,
    ticket: str | None,
) -> tuple[CurrentUser | None, str | None, dict | None, int]:
    """返回 (user, raw_pat, jwt_payload, close_code)。"""
    authorization = (websocket.headers.get("authorization") or "").strip()
    raw_pat = ""
    if authorization.lower().startswith("bearer "):
        candidate = authorization[7:].strip()
        if candidate.startswith(_PAT_PREFIXES):
            raw_pat = candidate
    if raw_pat:
        try:
            async with SessionLocal() as db:
                user = await _load_pat_user(db, raw_pat)
        except Exception:
            return None, raw_pat, None, 4401
        if not _notification_permitted(user):
            return None, raw_pat, None, 4403
        return user, raw_pat, None, 0
    try:
        payload = decode_access_token(await _resolve_ws_token(token, ticket) or "")
        user = await resolve_token_user(payload)
    except Exception:
        return None, None, None, 4401
    if not _notification_permitted(user):
        return None, None, None, 4403
    return user, None, payload, 0


async def _notification_ws_enabled(user_id: int) -> bool:
    async with open_bypass_session() as db:
        row = await db.get(NotificationPreference, user_id)
        return True if row is None else bool(row.websocket_enabled)


async def _notification_quiet_now(user_id: int) -> bool:
    """AUDIT-054：since_id 补推前复核用户当前是否处于免打扰时段。"""
    from agent_eval.services.notifications.matcher import in_quiet_hours

    async with open_bypass_session() as db:
        row = await db.get(NotificationPreference, user_id)
        if row is None or not row.quiet_hours:
            return False
        return in_quiet_hours(
            row.quiet_hours if isinstance(row.quiet_hours, dict) else None
        )


async def _notification_initial_replay(
    user_id: int,
    since_id: int | None,
    *,
    project_id: int | None = None,
    allowed_project_ids: frozenset[int] | None = None,
) -> dict[str, Any]:
    """R2-A44 / R2-D13：按 INBOX delivery id 游标补推未读站内消息。

    取 ``id > since_id`` 中**最新** 200 条（按 id 升序下发）；若仍有更早的未读
    未纳入本次补推，显式返回 ``replay_truncated=True`` 与 ``missed_count``，
    客户端据此调用 REST 收件箱刷新，避免静默丢失历史未读。
    """
    async with open_bypass_session() as db:
        conditions = [
            NotificationDelivery.user_id == user_id,
            NotificationDelivery.delivery_kind == "INBOX",
            NotificationDelivery.status != "DEAD",
        ]
        # AUDIT-058 / R3-A01：PAT 项目锁或 USER 白名单限制补推 / 统计范围
        if project_id is not None:
            conditions.append(NotificationEvent.project_id == int(project_id))
        if allowed_project_ids is not None:
            conditions.append(notification_pat_condition(allowed_project_ids))
        unread = int(
            await db.scalar(
                select(func.count(NotificationDelivery.id))
                .join(NotificationEvent, NotificationEvent.id == NotificationDelivery.event_id)
                .where(
                    *conditions,
                    NotificationDelivery.read_at.is_(None),
                )
            )
            or 0
        )
        if since_id is None:
            return {
                "frames": [],
                "unread": unread,
                "replay_truncated": False,
                "missed_count": 0,
            }
        replay_conditions = [
            *conditions,
            NotificationDelivery.read_at.is_(None),
            NotificationDelivery.id > int(since_id),
        ]
        total_matching = int(
            await db.scalar(
                select(func.count(NotificationDelivery.id))
                .join(NotificationEvent, NotificationEvent.id == NotificationDelivery.event_id)
                .where(*replay_conditions)
            )
            or 0
        )
        latest_rows = (
            await db.execute(
                select(NotificationDelivery, NotificationEvent)
                .join(NotificationEvent, NotificationEvent.id == NotificationDelivery.event_id)
                .where(*replay_conditions)
                .order_by(NotificationDelivery.id.desc())
                .limit(200)
            )
        ).all()
        rows = list(reversed(latest_rows))
        # AUDIT-029：补推的是 INBOX 行，帧内同时给出 inbox_delivery_id 以便客户端 ack
        frames = [
            delivery_frame(delivery, event, inbox_delivery_id=int(delivery.id))
            for delivery, event in rows
        ]
        missed_count = max(0, total_matching - len(rows))
        return {
            "frames": frames,
            "unread": unread,
            "replay_truncated": missed_count > 0,
            "missed_count": missed_count,
        }


async def _notification_initial_frames(
    user_id: int,
    since_id: int | None,
    *,
    project_id: int | None = None,
    allowed_project_ids: frozenset[int] | None = None,
) -> tuple[list[dict], int]:
    """兼容旧调用方：返回 ``(frames, unread)``；截断元信息见 ``_notification_initial_replay``。"""
    replay = await _notification_initial_replay(
        user_id,
        since_id,
        project_id=project_id,
        allowed_project_ids=allowed_project_ids,
    )
    return replay["frames"], replay["unread"]


async def _notification_ack_result(
    user_id: int,
    delivery_id: int,
    *,
    project_id: int | None = None,
    allowed_project_ids: frozenset[int] | None = None,
) -> tuple[int, int | None]:
    """返回 ``(unread_count, marked_inbox_delivery_id)``。"""
    async with open_bypass_session() as db:
        # AUDIT-029：外部 Agent 按 WS 帧上行 ack 时传入的是 WEBSOCKET 投递行 id，
        # 已读语义只认 INBOX 行——按同 (event_id, user_id) 映射后再标记，unread_count 才会递减。
        # AUDIT-058 / R3-A01：PAT 只能 ack 允许项目范围内事件对应的投递行。
        row = await resolve_inbox_delivery(
            db,
            user_id,
            delivery_id,
            project_id=project_id,
            allowed_project_ids=allowed_project_ids,
        )
        marked_inbox_id: int | None = None
        if row is not None:
            marked_inbox_id = int(row.id)
            if row.read_at is None:
                row.read_at = datetime.now()
                await db.commit()
        conditions = [
            NotificationDelivery.user_id == user_id,
            NotificationDelivery.delivery_kind == "INBOX",
            NotificationDelivery.status != "DEAD",
            NotificationDelivery.read_at.is_(None),
        ]
        stmt = select(func.count(NotificationDelivery.id))
        if project_id is not None:
            stmt = stmt.join(
                NotificationEvent,
                NotificationEvent.id == NotificationDelivery.event_id,
            )
            conditions.append(NotificationEvent.project_id == int(project_id))
        if allowed_project_ids is not None:
            if project_id is None:
                stmt = stmt.join(
                    NotificationEvent,
                    NotificationEvent.id == NotificationDelivery.event_id,
                )
            conditions.append(notification_pat_condition(allowed_project_ids))
        unread = int(await db.scalar(stmt.where(*conditions)) or 0)
        return unread, marked_inbox_id


async def _notification_ack(
    user_id: int,
    delivery_id: int,
    *,
    project_id: int | None = None,
    allowed_project_ids: frozenset[int] | None = None,
) -> int:
    unread, _inbox_id = await _notification_ack_result(
        user_id,
        delivery_id,
        project_id=project_id,
        allowed_project_ids=allowed_project_ids,
    )
    return unread


async def _revalidate_notification_ws(
    user: CurrentUser, raw_pat: str | None, payload: dict | None
) -> tuple[CurrentUser | None, frozenset[int] | None]:
    """复验连接身份并返回 fresh CurrentUser 与最新通知项目范围（R4-A01）。

    失败、权限被回收时返回 ``(None, None)``；调用方据此 4401 断连。令牌仍有效
    但 USER PAT 的 ``allowed_project_ids`` 被裁剪时，返回的 scope 已按最新令牌
    收窄，连接必须即时更新 ``scope_ids`` 过滤积压帧/实时帧/ack。
    """
    try:
        if raw_pat:
            async with SessionLocal() as db:
                fresh = await _load_pat_user(db, raw_pat)
        else:
            if payload is None:
                return None, None
            fresh = await resolve_token_user(payload)
    except Exception:
        return None, None
    if not _notification_permitted(fresh):
        return None, None
    return fresh, pat_notification_project_ids(fresh)


async def _notification_unread_count(
    user_id: int,
    *,
    project_id: int | None = None,
    allowed_project_ids: frozenset[int] | None = None,
) -> int:
    """按连接身份/项目范围计算未读 INBOX 数（R4-A02：受限 PAT 不得收到全局未读数）。"""
    async with open_bypass_session() as db:
        conditions = [
            NotificationDelivery.user_id == user_id,
            NotificationDelivery.delivery_kind == "INBOX",
            NotificationDelivery.status != "DEAD",
            NotificationDelivery.read_at.is_(None),
        ]
        stmt = select(func.count(NotificationDelivery.id))
        if project_id is not None or allowed_project_ids is not None:
            stmt = stmt.join(
                NotificationEvent,
                NotificationEvent.id == NotificationDelivery.event_id,
            )
        if project_id is not None:
            conditions.append(NotificationEvent.project_id == int(project_id))
        if allowed_project_ids is not None:
            conditions.append(notification_pat_condition(allowed_project_ids))
        return int(await db.scalar(stmt.where(*conditions)) or 0)


async def _delivery_project_id(delivery_id: int) -> int | None:
    async with open_bypass_session() as db:
        value = await db.scalar(
            select(NotificationEvent.project_id)
            .select_from(NotificationDelivery)
            .join(
                NotificationEvent,
                NotificationEvent.id == NotificationDelivery.event_id,
            )
            .where(NotificationDelivery.id == int(delivery_id))
        )
        return int(value) if value is not None else None


def _scope_notification_frame(
    event: Any, allowed_project_ids: frozenset[int] | None
) -> Any:
    """R5-A07：受限连接下发 ``notification.read_all`` 前裁剪 ``data.project_ids`` 交集。"""
    if allowed_project_ids is None or not isinstance(event, dict):
        return event
    if str(event.get("type") or "") != "notification.read_all":
        return event
    data = event.get("data")
    if not isinstance(data, dict) or "project_ids" not in data:
        return event
    raw_ids = data.get("project_ids")
    if not isinstance(raw_ids, (list, tuple, set, frozenset)):
        return event
    scoped: set[int] = set()
    for item in raw_ids:
        try:
            project_id = int(item)
        except (TypeError, ValueError):
            continue
        if project_id in allowed_project_ids:
            scoped.add(project_id)
    return {
        **event,
        "data": {**data, "project_ids": sorted(scoped)},
    }


def _notification_frame_allowed(
    event: Any, allowed_project_ids: frozenset[int] | None
) -> bool:
    """AUDIT-058 / R3-A01 / R4-A02：PAT 只能收到允许项目范围内的实时事件帧。

    * ``notification.created``：``data.project_id`` 必须落在令牌项目锁 / USER
      白名单内；
    * ``notification.read``：必须携带所属 ``data.project_id`` 且在白名单内，
      杜绝泄露白名单外投递行 ID；
    * ``notification.read_all``：全局 read-all 对受限连接可见（下发时会按连接
      scope 重算未读数）；带 ``data.project_ids`` 的范围 read-all 必须与连接
      白名单有交集。
    """
    if allowed_project_ids is None:
        return True
    if not isinstance(event, dict):
        return False
    frame_type = str(event.get("type") or "")
    data = event.get("data")
    if not isinstance(data, dict):
        return False
    if frame_type == "notification.created":
        project_id = data.get("project_id")
        try:
            return project_id is not None and int(project_id) in allowed_project_ids
        except (TypeError, ValueError):
            return False
    if frame_type == "notification.read":
        project_id = data.get("project_id")
        try:
            return project_id is not None and int(project_id) in allowed_project_ids
        except (TypeError, ValueError):
            return False
    if frame_type == "notification.read_all":
        project_ids = data.get("project_ids")
        if project_ids is None:
            return True
        if not isinstance(project_ids, (list, tuple, set, frozenset)):
            return False
        try:
            return any(int(item) in allowed_project_ids for item in project_ids)
        except (TypeError, ValueError):
            return False
    return False


@router.websocket("/ws/notifications")
async def notification_socket(
    websocket: WebSocket,
    token: str | None = Query(default=None),
    ticket: str | None = Query(default=None),
    since_id: int | None = Query(default=None),
) -> None:
    """个人通知实时流：默认 WebSocket 推送 + since_id 断线补推 + ack 已读。"""
    user, raw_pat, payload, error_code = await _resolve_notification_ws_user(
        websocket, token, ticket
    )
    if error_code or user is None:
        await websocket.accept()
        await websocket.close(code=error_code or 4401)
        return

    scope_ids = pat_notification_project_ids(user)
    if scope_ids is not None and not scope_ids:
        # SR-07：空范围 USER PAT 在握手阶段即一致拒绝（4401），
        # 不再首连成功 20 秒后复验才断开。
        await websocket.accept()
        await websocket.close(code=4401)
        return

    queue = await event_bus.subscribe_notifications(user.id)
    try:
        replay = await _notification_initial_replay(
            user.id,
            since_id,
            allowed_project_ids=scope_ids,
        )
        frames = replay["frames"]
        unread = replay["unread"]
        replay_truncated = bool(replay["replay_truncated"])
        missed_count = int(replay["missed_count"])
        # AUDIT-054：WS 关闭或处于免打扰时段时只发 ready（含未读数），不补推打扰帧。
        if frames and (
            not await _notification_ws_enabled(user.id)
            or await _notification_quiet_now(user.id)
        ):
            frames = []
            replay_truncated = False
            missed_count = 0
        await websocket.accept()
        await websocket.send_json(
            {
                "type": "ready",
                "data": {
                    "user_id": user.id,
                    "unread_count": unread,
                    "since_id": since_id,
                    # R2-D13：补推超过 200 条时显式告知客户端重置 REST 游标。
                    "replay_truncated": replay_truncated,
                    "missed_count": missed_count,
                },
            }
        )
        if replay_truncated:
            await websocket.send_json(
                {
                    "type": "replay_truncated",
                    "replay_truncated": True,
                    "missed_count": missed_count,
                    "data": {
                        "replay_truncated": True,
                        "missed_count": missed_count,
                        "since_id": since_id,
                        "unread_count": unread,
                    },
                }
            )
        for frame in frames:
            await websocket.send_json(frame)

        client_messages: asyncio.Queue[dict | None] = asyncio.Queue(maxsize=100)

        async def _read_client() -> None:
            try:
                while True:
                    message = await websocket.receive_json()
                    if isinstance(message, dict):
                        await client_messages.put(message)
            except (WebSocketDisconnect, RuntimeError):
                await client_messages.put(None)
            except Exception:
                await client_messages.put(None)

        reader = asyncio.create_task(_read_client())
        last_revalidated = time.monotonic()
        get_event = asyncio.create_task(queue.get())
        get_client = asyncio.create_task(client_messages.get())
        try:
            while not reader.done():
                done, _ = await asyncio.wait(
                    {get_event, get_client},
                    timeout=_REVALIDATE_INTERVAL_SECONDS,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                now_mono = time.monotonic()
                if now_mono - last_revalidated >= _REVALIDATE_INTERVAL_SECONDS:
                    last_revalidated = now_mono
                    fresh_user, fresh_scope = await _revalidate_notification_ws(
                        user, raw_pat, payload
                    )
                    if fresh_user is None or (
                        fresh_scope is not None and not fresh_scope
                    ):
                        await websocket.close(code=4401)
                        break
                    user = fresh_user
                    scope_ids = fresh_scope

                if get_client in done:
                    message = get_client.result()
                    if message is None:
                        break
                    frame_type = str(message.get("type") or "")
                    if frame_type == "ping":
                        await websocket.send_json(
                            {"type": "pong", "timestamp": datetime.now().isoformat()}
                        )
                    elif frame_type == "ack":
                        delivery_id = message.get("delivery_id")
                        if isinstance(delivery_id, int):
                            unread_count, inbox_delivery_id = (
                                await _notification_ack_result(
                                    user.id,
                                    delivery_id,
                                    allowed_project_ids=scope_ids,
                                )
                            )
                            # R3-A18：仅当 ack 真实标记到允许范围内的 INBOX 行时才广播
                            if inbox_delivery_id is not None:
                                ack_project_id = await _delivery_project_id(
                                    inbox_delivery_id
                                )
                                ack_data: dict[str, Any] = {
                                    "delivery_id": inbox_delivery_id,
                                    "inbox_delivery_id": inbox_delivery_id,
                                    "unread_count": unread_count,
                                }
                                if ack_project_id is not None:
                                    ack_data["project_id"] = ack_project_id
                                await event_bus.publish_notification(
                                    user.id,
                                    {"type": "notification.read", "data": ack_data},
                                )
                    get_client = asyncio.create_task(client_messages.get())

                # R3-A18：持久事件任务 + 处理客户端帧后复核 done()，避免 ack 期间
                # 已到达的 notification.created / notification.read 事件被旧 done 集合丢弃。
                if get_event.done() and not get_event.cancelled():
                    try:
                        event = get_event.result()
                    except (asyncio.CancelledError, Exception):
                        event = None
                    if (
                        event is not None
                        and await _notification_ws_enabled(user.id)
                        and _notification_frame_allowed(event, scope_ids)
                    ):
                        frame_type = (
                            str(event.get("type") or "")
                            if isinstance(event, dict)
                            else ""
                        )
                        if frame_type in {
                            "notification.read",
                            "notification.read_all",
                        }:
                            # R4-A02：按当前连接 scope 重算未读数，不泄露跨项目全局值。
                            scoped_unread = await _notification_unread_count(
                                user.id, allowed_project_ids=scope_ids
                            )
                            frame_data = dict(event.get("data") or {})
                            frame_data["unread_count"] = scoped_unread
                            event = {**event, "data": frame_data}
                        # R5-A07：白名单外 project_ids 元数据不得随 read_all 原样下发。
                        event = _scope_notification_frame(event, scope_ids)
                        await websocket.send_json(event)
                    get_event = asyncio.create_task(queue.get())

                if not done and await _notification_ws_enabled(user.id):
                    # 空闲心跳：20s 内无事件也无客户端帧时仍完成周期复验。
                    await websocket.send_json(
                        {"type": "ping", "timestamp": datetime.now().isoformat()}
                    )
        finally:
            for pending in (get_event, get_client):
                pending.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await pending
            reader.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await reader
    except WebSocketDisconnect:
        logger.debug("通知 WS 客户端断开 user=%s", user.id)
    except Exception as exc:
        logger.debug("通知 WS 会话结束 user=%s: %s", user.id, exc)
    finally:
        await event_bus.unsubscribe_notifications(user.id, queue)
