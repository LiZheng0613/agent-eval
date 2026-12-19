"""ARCH-009 §5.4：用例晋级 / 下发审批 Handler（复用既有四道门禁领域服务）。"""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.core.audit import write_audit
from agent_eval.core.context import CurrentUser, ProjectInfo
from agent_eval.core.exceptions import (
    ApprovalSourceStaleError,
    ForbiddenError,
    ValidationError,
)
from agent_eval.core.project_scope import assert_token_project_access
from agent_eval.db.session import open_bypass_session
from agent_eval.models.approval import ApprovalRequest
from agent_eval.models.candidate import CaseCandidate
from agent_eval.models.enums import ApprovalKind
from agent_eval.models.test_case import TestCase
from agent_eval.services.approvals.handlers.base import (
    ApprovalHandler,
    ReviewAction,
    canonical_hash,
    inactive_scope_reason,
    redact_payload,
)
from agent_eval.services.case_flow import service as case_flow_service


class CaseFlowHandler(ApprovalHandler):
    kinds = frozenset(
        {ApprovalKind.CASE_PROMOTION.value, ApprovalKind.CASE_TRANSFER.value}
    )

    async def submit_existing(
        self,
        db: AsyncSession,
        *,
        kind: str,
        payload: dict[str, Any],
        user: CurrentUser,
        project: ProjectInfo | None,
    ) -> list[Any] | None:
        if project is None:
            raise ValidationError("缺少项目上下文，无法提交用例流转申请")
        project_id = int(project.id)
        # A-05：在真正创建审批 / 变更候选前即校验当前令牌与项目上下文一致，
        # 避免越出当前项目后再从返回行上补救。
        if user.project_id is not None and int(user.project_id) != project_id:
            raise ForbiddenError(
                "API Token 已锁定其他项目，禁止跨项目提交用例流转申请",
                code="APPROVAL_PROJECT_LOCKED",
            )
        try:
            assert_token_project_access(user, project_id)
        except HTTPException as exc:
            raise ForbiddenError(
                str(exc.detail), code="APPROVAL_PROJECT_LOCKED"
            ) from exc
        candidate_id = payload.get("candidate_id")
        ids: list[int] = []
        if isinstance(candidate_id, int):
            # A-05：candidate_id 分支必须以当前项目校验候选归属，防止 A 项目上下文
            # 携带 B 项目候选 ID 触发跨项目转交 / 生成不可见审批单。
            candidate = await db.get(CaseCandidate, candidate_id)
            candidate_project_id: int | None = None
            if candidate is not None:
                candidate_project_id = int(candidate.project_id)
            else:
                # db 可能受 RLS 限制看不到其他项目候选；再以受控 bypass 复核归属。
                async with open_bypass_session() as bypass:
                    candidate_project_id = await bypass.scalar(
                        select(CaseCandidate.project_id).where(
                            CaseCandidate.id == candidate_id
                        )
                    )
                if candidate_project_id is not None:
                    candidate_project_id = int(candidate_project_id)
            if (
                candidate_project_id is not None
                and candidate_project_id != project_id
            ):
                raise ForbiddenError(
                    "候选坏例不属于当前项目，禁止跨项目转交",
                    code="APPROVAL_PROJECT_LOCKED",
                )
            outcome = await case_flow_service.transfer_candidate_to_dev(
                candidate_id,
                operator=user,
                note=payload.get("note"),
                attached_trace_uid=payload.get("attached_trace_uid"),
            )
            ids = [int(outcome.id)]
        else:
            raw_ids = payload.get("case_ids") or payload.get("source_case_ids") or []
            case_ids = [int(item) for item in raw_ids if str(item).isdigit()]
            if not case_ids:
                raise ValidationError("case_ids 至少选择一条用例")
            outcomes = await case_flow_service.submit_promotion(
                project_id,
                case_ids,
                operator=user,
                note=payload.get("note"),
                attached_trace_uid=payload.get("attached_trace_uid"),
            )
            ids = [int(item.id) for item in outcomes]
        async with open_bypass_session() as bypass:
            rows = (
                await bypass.execute(
                    select(ApprovalRequest)
                    .where(
                        ApprovalRequest.id.in_(ids),
                        ApprovalRequest.kind.in_(self.kinds),
                    )
                    .order_by(ApprovalRequest.id)
                )
            ).scalars().all()
        return list(rows)

    async def stale(self, db: AsyncSession, approval: Any) -> bool:
        # A-04：源 / 目标项目或业务域停用后审批必须判定过期，禁止被重提复活。
        if await inactive_scope_reason(db, approval) is not None:
            return True
        if approval.source_case_id is None:
            return False
        # 坏例候选（source_version=0）无稳定源用例版本，不做漂移判定
        if not approval.source_version:
            return False
        case = await db.get(TestCase, int(approval.source_case_id))
        if case is None or case.deleted_at is not None:
            return True
        if int(case.current_version) != int(approval.source_version):
            return True
        if approval.source_hash:
            snapshot = redact_payload(
                await case_flow_service._latest_snapshot(db, case)
            )
            if canonical_hash(snapshot) != approval.source_hash:
                return True
        return False

    async def execute(
        self,
        db: AsyncSession,
        approval: Any,
        *,
        reviewer: CurrentUser,
        action: ReviewAction,
    ) -> int | None:
        # A-04：执行前二次校验活跃态；A-03 的源行锁漂移校验在 approve_promotion 内完成。
        if await inactive_scope_reason(db, approval) is not None:
            raise ApprovalSourceStaleError("审批关联项目或业务域已停用，审批单已置为 STALE")
        outcome = await case_flow_service.approve_promotion(
            int(approval.id),
            project_id=int(approval.target_project_id or 0),
            reviewer=reviewer,
            comment=action.comment,
            preserve_golden=bool(action.preserve_golden),
            break_glass=bool(action.break_glass),
            session=db,
        )
        return int(outcome.target_case_id) if outcome.target_case_id else None

    async def on_reject(
        self,
        db: AsyncSession,
        approval: Any,
        *,
        reviewer: CurrentUser,
    ) -> None:
        candidate_id = getattr(approval, "source_candidate_id", None)
        if candidate_id is None and str(approval.resource_type) == "case_candidate":
            candidate_id = approval.resource_id
        if candidate_id is None:
            return
        candidate = await db.get(CaseCandidate, int(candidate_id))
        if (
            candidate is None
            or candidate.status == "PROMOTED"
            or candidate.promoted_case_id is not None
        ):
            return
        candidate.status = "REJECTED"
        candidate.reviewed_by = reviewer.username
        write_audit(
            db,
            project_id=candidate.project_id,
            domain_id=approval.source_domain_id,
            user=reviewer,
            action="case_candidate:returned",
            resource="case_candidate",
            resource_id=int(candidate.id),
            detail={
                "approval_id": int(approval.id),
                "outcome": "REJECTED",
                "to_status": "REJECTED",
            },
        )

    async def on_withdraw(
        self,
        db: AsyncSession,
        approval: Any,
        *,
        operator: CurrentUser,
    ) -> None:
        candidate_id = getattr(approval, "source_candidate_id", None)
        if candidate_id is None and str(approval.resource_type) == "case_candidate":
            candidate_id = approval.resource_id
        if candidate_id is None:
            return
        candidate = await db.get(CaseCandidate, int(candidate_id))
        if (
            candidate is None
            or candidate.status == "PROMOTED"
            or candidate.promoted_case_id is not None
        ):
            return
        if candidate.status == "TRIAGED":
            candidate.status = "NEW"
        write_audit(
            db,
            project_id=candidate.project_id,
            domain_id=approval.source_domain_id,
            user=operator,
            action="case_candidate:returned",
            resource="case_candidate",
            resource_id=int(candidate.id),
            detail={
                "approval_id": int(approval.id),
                "outcome": "WITHDRAWN",
                "to_status": candidate.status,
            },
        )


__all__ = ["CaseFlowHandler"]
