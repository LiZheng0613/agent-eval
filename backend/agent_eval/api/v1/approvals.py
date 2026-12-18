"""ARCH-009 §7：唯一规范审批 REST API ``/api/v1/approvals``。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.core.authz import get_current_project
from agent_eval.core.context import CurrentUser, ProjectInfo, current_project_var
from agent_eval.core.security import get_current_user
from agent_eval.db.session import get_db
from agent_eval.schemas.approval import (
    ApprovalCommentRequest,
    ApprovalDecisionRequest,
    ApprovalRejectRequest,
    ApprovalResubmitRequest,
    ApprovalSubmitRequest,
)
from agent_eval.services.approvals import ApprovalService
from agent_eval.services.approvals.handlers.base import ReviewAction, redact_payload

router = APIRouter(prefix="/approvals", tags=["统一审批中心"])
_service = ApprovalService()


async def _optional_project(
    request: Request,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ProjectInfo | None:
    """统一审批可选项目上下文（R1-D01 严格校验）。

    * 未传 ``X-Project-Id`` / ``X-Project-Code`` 或值为空白：返回 ``None``，
      允许免项目类型（``DOMAIN_REGISTRATION`` / ``JOIN_DOMAIN`` 等）正常流转；
    * 显式传入项目头但非法 / 无权 / 不存在：直接抛出 400/403/404，绝不静默吞掉，
      避免客户端租户头错误被掩盖后落入其他错误路径。
    """
    project_id_header = (request.headers.get("X-Project-Id") or "").strip()
    project_code_header = (request.headers.get("X-Project-Code") or "").strip()
    if not project_id_header and not project_code_header:
        # SR-02：无头请求保留 get_current_user 已绑定的项目上下文
        # （PROJECT PAT 或默认项目 JWT），而不是无条件丢弃为 None。
        return current_project_var.get()
    return await get_current_project(request=request, user=user, db=db)


@router.post("", summary="统一提交审批申请（按 kind 校验强类型请求体）")
async def submit_approval(
    payload: ApprovalSubmitRequest,
    user: CurrentUser = Depends(get_current_user),
    project: ProjectInfo | None = Depends(_optional_project),
) -> dict:
    rows = await _service.submit(
        kind=payload.kind.value,
        payload=payload.merged_payload(),
        user=user,
        project=project,
    )
    created_items: list[dict] = []
    for row in rows:
        entry: dict = {
            "id": int(row.id),
            "kind": row.kind,
            "category": row.category,
            "status": row.status,
            "title": row.title,
            "deep_link": f"/approvals?id={int(row.id)}",
        }
        if row.category == "CASE":
            entry["direction"] = row.direction
            entry["action_type"] = row.action_type
            entry["source_case_id"] = row.source_case_id
            entry["target_case_id"] = row.target_case_id
            entry["gate_report"] = (
                redact_payload(row.gate_report) if row.gate_report is not None else None
            )
        created_items.append(entry)
    return {
        "created": created_items,
        "count": len(created_items),
    }


@router.get("", summary="统一审批箱列表")
async def list_approvals(
    box: str = Query(default="incoming", pattern="^(incoming|outgoing|history)$"),
    category: str | None = Query(default=None),
    kind: str | None = Query(default=None),
    status: str | None = Query(default=None),
    domain_id: int | None = Query(default=None),
    project_id: int | None = Query(default=None),
    keyword: str | None = Query(default=None, max_length=128),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=200),
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    return await _service.list_approvals(
        user=user,
        box=box,
        category=category,
        kind=kind,
        status=status,
        domain_id=domain_id,
        project_id=project_id,
        keyword=keyword,
        page=page,
        page_size=page_size,
    )


@router.get("/summary", summary="顶栏徽标与审批中心计数")
async def approval_summary(
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    return await _service.get_summary(user=user)


@router.get("/pending-map", summary="按资源批量查在途审批单映射")
async def approval_pending_map(
    resource_type: str = Query(...),
    resource_ids: list[int] | None = Query(default=None),
    resource_ids_csv: str | None = Query(default=None),
    include_actionable: bool = Query(
        default=False, description="是否一并返回退回修改 / 源漂移等待处置单据"
    ),
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    wanted = list(resource_ids or [])
    if resource_ids_csv:
        wanted.extend(
            int(item) for item in resource_ids_csv.split(",") if item.strip().isdigit()
        )
    mapping = await _service.get_pending_map(
        user=user,
        resource_type=resource_type,
        resource_ids=wanted,
        include_actionable=include_actionable,
    )
    return {"items": {str(key): value for key, value in mapping.items()}}


@router.get("/{approval_id}", summary="审批详情（脱敏明细 + 实时动作 + 审计时间线）")
async def approval_detail(
    approval_id: int,
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    return await _service.get_detail(approval_id, user=user)


@router.get("/{approval_id}/evidence-trace", summary="用例流转单附带的脱敏执行证据")
async def approval_evidence_trace(
    approval_id: int,
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    return await _service.get_evidence_trace(approval_id, user=user)


@router.post("/{approval_id}/approve", summary="审批通过并执行")
async def approve_approval(
    approval_id: int,
    payload: ApprovalDecisionRequest | None = None,
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    action = ReviewAction(
        comment=payload.comment if payload else None,
        approved_role_id=payload.approved_role_id if payload else None,
        preserve_golden=bool(payload.preserve_golden) if payload else False,
        overwrite_existing=bool(payload.overwrite_existing) if payload else False,
        credential_patch=payload.credential_patch if payload else None,
        confirm_no_auth=bool(payload.confirm_no_auth) if payload else False,
        break_glass=bool(payload.break_glass) if payload else False,
    )
    return await _service.approve(approval_id, user=user, action=action)


@router.post("/{approval_id}/reject", summary="审批拒绝（原因必填）")
async def reject_approval(
    approval_id: int,
    payload: ApprovalRejectRequest,
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    return await _service.reject(
        approval_id, user=user, comment=payload.comment
    )


@router.post("/{approval_id}/request-changes", summary="退回修改（意见必填）")
async def request_changes_approval(
    approval_id: int,
    payload: ApprovalCommentRequest,
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    return await _service.request_changes(
        approval_id, user=user, comment=payload.comment
    )


@router.post("/{approval_id}/withdraw", summary="申请人撤回")
async def withdraw_approval(
    approval_id: int,
    payload: ApprovalResubmitRequest | None = None,
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    return await _service.withdraw(
        approval_id,
        user=user,
        comment=payload.comment if payload else None,
    )


@router.post("/{approval_id}/resubmit", summary="申请人刷新快照并重新提交")
async def resubmit_approval(
    approval_id: int,
    payload: ApprovalResubmitRequest | None = None,
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    return await _service.resubmit(
        approval_id,
        user=user,
        comment=payload.comment if payload else None,
    )


__all__ = ["router"]
