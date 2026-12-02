"""Dev ↔ QA 用例流转 API：上游拉取、Diff 同步与晋级评审。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from billing_qa.core.authz import get_current_project
from billing_qa.core.context import CurrentUser, ProjectInfo
from billing_qa.core.security import get_current_user
from billing_qa.db.session import get_db
from billing_qa.schemas.case_flow import (
    PromotionDetail,
    PromotionList,
    PromotionOut,
    PromotionReviewRequest,
    PromotionSubmitRequest,
    PullRequest,
    PullResult,
    SyncUpstreamResult,
    UpstreamCaseList,
    UpstreamDiff,
    UpstreamUpdateItem,
)
from billing_qa.services.case_flow import service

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


@router.post("/pull", response_model=PullResult, summary="批量拉取 QA 子集到 Dev")
async def pull_cases(
    payload: PullRequest,
    project: ProjectInfo = Depends(get_current_project),
    user: CurrentUser = Depends(get_current_user),
) -> PullResult:
    return await service.pull_subset_from_qa(
        project.id,
        payload.qa_case_ids,
        operator=user,
        conflict_policy=payload.conflict_policy,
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
    summary="用 QA 最新快照覆盖 Dev 用例",
)
async def sync_case_upstream(
    case_id: int,
    user: CurrentUser = Depends(get_current_user),
) -> SyncUpstreamResult:
    result = await service.sync_from_upstream(case_id, operator=user)
    return SyncUpstreamResult(**result)


@router.post(
    "/cases/{case_id}/ignore-upstream",
    summary="忽略 QA 上游版本，保留本地调测稿",
)
async def ignore_case_upstream(
    case_id: int,
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    return await service.ignore_upstream_version(case_id, operator=user)


@router.post(
    "/promotions",
    response_model=list[PromotionOut],
    summary="发起用例晋级（立即返回四道门禁报告）",
)
async def submit_promotion(
    payload: PromotionSubmitRequest,
    project: ProjectInfo = Depends(get_current_project),
    user: CurrentUser = Depends(get_current_user),
) -> list[PromotionOut]:
    return await service.submit_promotion(
        project.id,
        payload.source_case_ids,
        operator=user,
        note=payload.note,
    )


@router.get("/promotions", response_model=PromotionList, summary="晋级单列表")
async def list_promotions(
    project: ProjectInfo = Depends(get_current_project),
    status: str | None = Query(default=None),
    direction: str | None = Query(default=None, pattern="^(submitted|review)$"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
) -> PromotionList:
    return await service.list_promotions(
        db,
        project.id,
        status=status,
        direction=direction,
        page=page,
        page_size=page_size,
    )


@router.get(
    "/promotions/{promotion_id}",
    response_model=PromotionDetail,
    summary="晋级单详情（快照 Diff + 门禁报告 + 执行证据）",
)
async def promotion_detail(
    promotion_id: int,
    project: ProjectInfo = Depends(get_current_project),
) -> PromotionDetail:
    return await service.get_promotion_detail(promotion_id, project_id=project.id)


@router.post(
    "/promotions/{promotion_id}/approve",
    response_model=PromotionOut,
    summary="批准晋级并事务合入 QA",
)
async def approve_promotion(
    promotion_id: int,
    payload: PromotionReviewRequest | None = None,
    project: ProjectInfo = Depends(get_current_project),
    user: CurrentUser = Depends(get_current_user),
) -> PromotionOut:
    return await service.approve_promotion(
        promotion_id,
        project_id=project.id,
        reviewer=user,
        comment=payload.comment if payload else None,
    )


@router.post(
    "/promotions/{promotion_id}/request-changes",
    response_model=PromotionOut,
    summary="退回开发修改",
)
async def request_changes(
    promotion_id: int,
    payload: PromotionReviewRequest,
    project: ProjectInfo = Depends(get_current_project),
    user: CurrentUser = Depends(get_current_user),
) -> PromotionOut:
    return await service.request_changes_promotion(
        promotion_id,
        project_id=project.id,
        reviewer=user,
        comment=payload.comment or "",
    )


@router.post(
    "/promotions/{promotion_id}/reject",
    response_model=PromotionOut,
    summary="拒绝晋级",
)
async def reject_promotion(
    promotion_id: int,
    payload: PromotionReviewRequest | None = None,
    project: ProjectInfo = Depends(get_current_project),
    user: CurrentUser = Depends(get_current_user),
) -> PromotionOut:
    return await service.reject_promotion(
        promotion_id,
        project_id=project.id,
        reviewer=user,
        comment=payload.comment if payload else None,
    )
