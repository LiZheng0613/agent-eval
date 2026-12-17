"""Dev ↔ QA 用例流转 API：上游拉取、Diff 同步与晋级评审。"""

from __future__ import annotations

from fastapi import APIRouter, Body, Depends, Query
from pydantic import BaseModel, Field

from agent_eval.core.authz import get_current_project, require_permission
from agent_eval.core.context import CurrentUser, ProjectInfo
from agent_eval.core.exceptions import AppError
from agent_eval.core.security import get_current_user
from agent_eval.schemas.case_flow import (
    PullRequest,
    PullResult,
    SyncUpstreamResult,
    UpstreamCaseList,
    UpstreamDiff,
    UpstreamUpdateItem,
)
from agent_eval.services.case_flow import service

router = APIRouter(
    prefix="/case-flow",
    tags=["用例流转"],
    dependencies=[Depends(get_current_project)],
)


@router.get(
    "/upstream-cases",
    response_model=UpstreamCaseList,
    summary="预览同域 QA 用例全集",
)
async def list_upstream_cases(
    project: ProjectInfo = Depends(get_current_project),
    user: CurrentUser = Depends(get_current_user),
    tag: str | None = Query(default=None, description="用例标签模糊筛选"),
    caliber: str | None = Query(default=None, description="业务口径关键词"),
    module: str | None = Query(default=None, description="模块标签关键词"),
    keyword: str | None = Query(default=None, description="编号/名称/描述关键词"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=200),
) -> UpstreamCaseList:
    return await service.list_upstream_qa_cases(
        project.id,
        operator=user,
        tag=tag,
        caliber=caliber,
        module=module,
        keyword=keyword,
        page=page,
        page_size=page_size,
    )


@router.post("/pull", response_model=PullResult, summary="直接拉取已停用，请走审批流转单")
async def pull_cases(
    payload: PullRequest,
    project: ProjectInfo = Depends(get_current_project),
    user: CurrentUser = Depends(get_current_user),
) -> PullResult:
    raise AppError(
        "直接拉取已停用；请由 QA 发起 QA→DEV 流转单（POST /api/v1/approvals，kind=CASE_TRANSFER），由开发审批后合入",
        code="DIRECT_PULL_DISABLED",
        status_code=400,
    )


@router.get(
    "/upstream-updates",
    response_model=list[UpstreamUpdateItem],
    summary="检查 Dev 用例的上游更新",
)
async def list_upstream_updates(
    project: ProjectInfo = Depends(get_current_project),
    user: CurrentUser = Depends(get_current_user),
) -> list[UpstreamUpdateItem]:
    return await service.check_upstream_updates(project.id, operator=user)


@router.get(
    "/cases/{case_id}/upstream-diff",
    response_model=UpstreamDiff,
    summary="查看 Dev 用例与 QA 上游的字段级 Diff",
)
async def case_upstream_diff(
    case_id: int,
    user: CurrentUser = Depends(get_current_user),
) -> UpstreamDiff:
    return await service.get_upstream_diff(case_id, operator=user)


@router.post(
    "/cases/{case_id}/sync-upstream",
    response_model=SyncUpstreamResult,
    summary="直接覆盖已停用，请走审批流转单",
)
async def sync_case_upstream(
    case_id: int,
    user: CurrentUser = Depends(get_current_user),
) -> SyncUpstreamResult:
    raise AppError(
        "直接同步覆盖已停用；请由 QA 发起 QA→DEV 流转单，由开发审批后合入",
        code="DIRECT_SYNC_DISABLED",
        status_code=400,
    )


class UpstreamIgnoreRequest(BaseModel):
    reason: str | None = Field(default=None, max_length=500)


@router.post(
    "/cases/{case_id}/ignore-upstream",
    summary="忽略 QA 上游版本，保留本地调测稿",
    dependencies=[Depends(require_permission("case:update"))],
)
async def ignore_case_upstream(
    case_id: int,
    payload: UpstreamIgnoreRequest | None = Body(default=None),
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    return await service.ignore_upstream_version(
        case_id, operator=user, reason=payload.reason if payload else None
    )
