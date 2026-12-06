"""Dev ↔ QA 用例流转 API：上游拉取、Diff 同步与晋级评审。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.core.authz import get_current_project
from agent_eval.core.context import CurrentUser, ProjectInfo
from agent_eval.core.exceptions import AppError
from agent_eval.core.security import get_current_user
from agent_eval.db.session import get_db
from agent_eval.schemas.case_flow import (
    CandidateTransferRequest,
    PromotionDetail,
    PromotionEvidenceTrace,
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
        "直接拉取已停用；请由 QA 发起 QA→DEV 流转单（POST /api/v1/case-flow/transfers），由开发审批后合入",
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
    summary="发起用例流转（按当前项目阶段自动判定方向）",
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
        attached_trace_uid=payload.attached_trace_uid,
    )


@router.post(
    "/transfers",
    response_model=list[PromotionOut],
    summary="统一用例流转入口（兼容 promotions 别名）",
)
async def submit_transfer(
    payload: PromotionSubmitRequest,
    project: ProjectInfo = Depends(get_current_project),
    user: CurrentUser = Depends(get_current_user),
) -> list[PromotionOut]:
    return await service.submit_promotion(
        project.id,
        payload.source_case_ids,
        operator=user,
        note=payload.note,
        attached_trace_uid=payload.attached_trace_uid,
    )


@router.post(
    "/candidates/{candidate_id}/transfer-to-dev",
    response_model=PromotionOut,
    summary="QA 候选坏例一键转交 DEV 审批",
)
async def transfer_candidate_to_dev(
    candidate_id: int,
    payload: CandidateTransferRequest | None = None,
    project: ProjectInfo = Depends(get_current_project),
    user: CurrentUser = Depends(get_current_user),
) -> PromotionOut:
    return await service.transfer_candidate_to_dev(
        candidate_id,
        operator=user,
        note=payload.note if payload else None,
        attached_trace_uid=payload.attached_trace_uid if payload else None,
    )


@router.get("/promotions", response_model=PromotionList, summary="晋级单列表")
async def list_promotions(
    project: ProjectInfo = Depends(get_current_project),
    user: CurrentUser = Depends(get_current_user),
    status: str | None = Query(default=None),
    direction: str | None = Query(
        default=None,
        pattern="^(submitted|review|DEV_TO_QA|QA_TO_DEV)$",
    ),
    box: str | None = Query(default=None, pattern="^(incoming|outgoing|all)$"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
) -> PromotionList:
    return await service.list_promotions(
        db,
        project.id,
        operator=user,
        status=status,
        direction=direction,
        box=None if box in (None, "all") else box,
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
    user: CurrentUser = Depends(get_current_user),
) -> PromotionDetail:
    return await service.get_promotion_detail(promotion_id, project_id=project.id, operator=user)


@router.get(
    "/promotions/{promotion_id}/evidence-trace",
    response_model=PromotionEvidenceTrace,
    summary="受控查看流转单附带的对方空间 Trace",
)
async def promotion_evidence_trace(
    promotion_id: int,
    project: ProjectInfo = Depends(get_current_project),
    user: CurrentUser = Depends(get_current_user),
) -> PromotionEvidenceTrace:
    return await service.get_promotion_evidence_trace(
        promotion_id, project_id=project.id, operator=user
    )


@router.post(
    "/promotions/{promotion_id}/withdraw",
    response_model=PromotionOut,
    summary="发起方撤回待审批流转单",
)
async def withdraw_promotion(
    promotion_id: int,
    project: ProjectInfo = Depends(get_current_project),
    user: CurrentUser = Depends(get_current_user),
) -> PromotionOut:
    return await service.withdraw_promotion(
        promotion_id, project_id=project.id, operator=user
    )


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
        preserve_golden=bool(payload.preserve_golden) if payload else False,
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
