"""批量任务处理视图 API。"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.core.authz import (
    effective_permissions,
    get_current_project,
    require_any,
    require_module_access,
)
from agent_eval.core.context import CurrentUser
from agent_eval.core.exceptions import NotFoundError
from agent_eval.core.schedule_time import normalize_local
from agent_eval.core.security import get_current_user
from agent_eval.db.session import get_db
from agent_eval.models.task import BatchTask
from agent_eval.schemas.common import Page
from agent_eval.schemas.triage import (
    TriageAssigneeOut,
    TriageBulkIn,
    TriageBulkOut,
    TriageClusterOut,
    TriageEventOut,
    TriageItemOut,
    TriageSummaryOut,
    TriageUpdateIn,
)
from agent_eval.services.triage import service

router = APIRouter(
    prefix="/tasks/{task_id}/triage",
    tags=["批量任务处理"],
    dependencies=[
        Depends(get_current_project),
        Depends(require_module_access("task:read", ("task:triage", "execution:annotate"))),
    ],
)


async def _get_task(db: AsyncSession, task_id: int) -> BatchTask:
    task = await db.get(BatchTask, task_id)
    if task is None:
        raise NotFoundError("批量任务不存在")
    return task


def _can_write(user: CurrentUser) -> bool:
    return bool(
        effective_permissions(user).intersection({"task:triage", "execution:annotate"})
    )


@router.get("/summary", response_model=TriageSummaryOut, summary="处理进度汇总")
async def triage_summary(
    task_id: int,
    range: Literal["24h", "7d", "30d"] | None = Query(
        default=None, description="统计时间范围（按执行 finished_at）"
    ),
    since: datetime | None = Query(default=None, description="起始时间（含）"),
    until: datetime | None = Query(default=None, description="截止时间（含）"),
    environment_id: int | None = Query(
        default=None, ge=0, description="执行环境筛选；0 表示未绑定环境（UNBOUND）"
    ),
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> TriageSummaryOut:
    task = await _get_task(db, task_id)
    return await service.triage_summary(
        db,
        task,
        allow_write=_can_write(user),
        range_key=range,
        since=normalize_local(since),
        until=normalize_local(until),
        environment_id=environment_id,
    )


@router.get("/items", response_model=Page[TriageItemOut], summary="处理用例分页")
async def triage_items(
    task_id: int,
    scope: Literal["queue", "actionable"] = Query(default="actionable"),
    stage: Literal["UNASSIGNED", "IN_PROGRESS", "PENDING_VERIFY", "DONE", "IGNORED"]
    | None = None,
    assignee: str | None = None,
    issue_type: str | None = None,
    issue_type_unset: bool = False,
    error_code: str | None = None,
    error_kind: str | None = None,
    tag: str | None = None,
    tag_unset: bool = False,
    priority: str | None = Query(default=None, pattern="^(P0|P1|P2)$"),
    keyword: str | None = None,
    mine: bool = False,
    range: Literal["24h", "7d", "30d"] | None = Query(
        default=None, description="统计时间范围（按执行 finished_at）"
    ),
    since: datetime | None = Query(default=None, description="起始时间（含）"),
    until: datetime | None = Query(default=None, description="截止时间（含）"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
    environment_id: int | None = Query(
        default=None, ge=0, description="执行环境筛选；0 表示未绑定环境（UNBOUND）"
    ),
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> Page[TriageItemOut]:
    task = await _get_task(db, task_id)
    items, total = await service.triage_items(
        db,
        task,
        scope=scope,
        stage=stage,
        assignee=assignee,
        issue_type=issue_type,
        issue_type_unset=issue_type_unset,
        error_code=error_code,
        error_kind=error_kind,
        tag=tag,
        tag_unset=tag_unset,
        priority=priority,
        keyword=keyword,
        mine=mine,
        actor_username=user.username,
        page=page,
        page_size=page_size,
        allow_write=_can_write(user),
        range_key=range,
        since=normalize_local(since),
        until=normalize_local(until),
        environment_id=environment_id,
    )
    return Page[TriageItemOut](items=items, total=total, page=page, page_size=page_size)


@router.patch(
    "/items/{execution_id}",
    response_model=TriageItemOut,
    summary="更新单条处理记录",
    dependencies=[Depends(require_any("task:triage", "execution:annotate"))],
)
async def update_triage(
    task_id: int,
    execution_id: int,
    payload: TriageUpdateIn,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> TriageItemOut:
    task = await _get_task(db, task_id)
    return await service.update_triage(db, task, execution_id, payload, user)


@router.post(
    "/bulk",
    response_model=TriageBulkOut,
    summary="批量处理",
    dependencies=[Depends(require_any("task:triage", "execution:annotate"))],
)
async def bulk_triage(
    task_id: int,
    payload: TriageBulkIn,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> TriageBulkOut:
    task = await _get_task(db, task_id)
    return await service.bulk_triage(db, task, payload, user)


@router.get(
    "/assignees",
    response_model=list[TriageAssigneeOut],
    summary="可分配成员及处理负载",
)
async def triage_assignees(
    task_id: int,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> list[TriageAssigneeOut]:
    task = await _get_task(db, task_id)
    return await service.triage_assignees(db, task, allow_write=_can_write(user))


@router.get(
    "/items/{execution_id}/events",
    response_model=list[TriageEventOut],
    summary="处理记录时间线",
)
async def triage_events(
    task_id: int,
    execution_id: int,
    range: Literal["24h", "7d", "30d"] | None = Query(
        default=None, description="统计时间范围（按执行 finished_at）"
    ),
    since: datetime | None = Query(default=None, description="起始时间（含）"),
    until: datetime | None = Query(default=None, description="截止时间（含）"),
    environment_id: int | None = Query(
        default=None, ge=0, description="执行环境筛选；0 表示未绑定环境（UNBOUND）"
    ),
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> list[TriageEventOut]:
    task = await _get_task(db, task_id)
    return await service.triage_events(
        db,
        task,
        execution_id,
        allow_write=_can_write(user),
        range_key=range,
        since=normalize_local(since),
        until=normalize_local(until),
        environment_id=environment_id,
    )


@router.get(
    "/clusters",
    response_model=list[TriageClusterOut],
    summary="按问题归属与标签聚合",
)
async def triage_clusters(
    task_id: int,
    range: Literal["24h", "7d", "30d"] | None = Query(
        default=None, description="统计时间范围（按执行 finished_at）"
    ),
    since: datetime | None = Query(default=None, description="起始时间（含）"),
    until: datetime | None = Query(default=None, description="截止时间（含）"),
    environment_id: int | None = Query(
        default=None, ge=0, description="执行环境筛选；0 表示未绑定环境（UNBOUND）"
    ),
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> list[TriageClusterOut]:
    task = await _get_task(db, task_id)
    return await service.triage_clusters(
        db,
        task,
        allow_write=_can_write(user),
        range_key=range,
        since=normalize_local(since),
        until=normalize_local(until),
        environment_id=environment_id,
    )
