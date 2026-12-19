"""用例候选池：创建、分诊、拒绝与转正。"""

from __future__ import annotations

import hashlib
import json

from fastapi import APIRouter, Depends, Query
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.api.v1.cases import (
    _add_revision,
    _enforce_case_workflow_rbac,
    _ensure_case_code_available,
    _normalize_custom_fields,
    _persist_cleared_dataset_version,
    _validate_references,
    _validate_strategy,
)
from agent_eval.core.authz import get_current_project, require_module_access, require_permission
from agent_eval.core.context import CurrentUser, current_project_stage_var
from agent_eval.core.exceptions import ConflictError, NotFoundError, ValidationError
from agent_eval.core.search import keyword_condition
from agent_eval.core.security import get_current_operator, get_current_user
from agent_eval.db.session import current_project_id, get_db
from agent_eval.models.candidate import CaseCandidate
from agent_eval.models.enums import RevisionChangeType
from agent_eval.models.test_case import TestCase
from agent_eval.schemas.case import CaseCreate
from agent_eval.schemas.common import Page
from agent_eval.schemas.ops import (
    CandidateCreate,
    CandidateOut,
    CandidatePromoteOut,
    CandidatePromoteRequest,
    CandidateUpdate,
)
from agent_eval.services.case_flow.service import (
    candidate_inflight_approval_id,
    lock_candidate_inflight_approvals,
    normalize_candidate_draft,
)
from agent_eval.services.case_workbench import fields as field_service
from agent_eval.services.facts import ensure_review_gate
from agent_eval.services.revision.refs import refresh_template_refs

router = APIRouter(
    prefix="/candidates",
    tags=["用例候选池"],
    dependencies=[
        Depends(get_current_project),
        Depends(require_module_access("candidate:read", ("candidate:triage", "candidate:promote")))
    ],
)


def _dedupe_hash(raw_question: str, context: dict | None) -> str:
    payload = json.dumps(
        {
            "question": " ".join((raw_question or "").split()).lower(),
            "context": context or {},
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


async def _get_candidate(db: AsyncSession, candidate_id: int) -> CaseCandidate:
    candidate = await db.get(CaseCandidate, candidate_id)
    if candidate is None:
        raise NotFoundError("候选用例不存在")
    return candidate


async def _get_candidate_for_update(
    db: AsyncSession, candidate_id: int
) -> CaseCandidate:
    """R3-A06：候选修改类入口统一加行锁，避免与审批转交/转正并发交错。"""
    candidate = (
        await db.execute(
            select(CaseCandidate)
            .where(CaseCandidate.id == candidate_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if candidate is None:
        raise NotFoundError("候选用例不存在")
    return candidate


async def _assert_no_inflight_candidate_transfer(
    db: AsyncSession, candidate_id: int
) -> None:
    pending = await candidate_inflight_approval_id(db, int(candidate_id))
    if pending is not None:
        raise ConflictError("该候选已转交开发审批中，请等待审批或先撤回")


@router.get("", response_model=Page[CandidateOut], summary="候选池列表")
async def list_candidates(
    status: str | None = None,
    source: str | None = None,
    keyword: str | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
) -> Page[CandidateOut]:
    conditions = []
    if status:
        conditions.append(CaseCandidate.status == status)
    if source:
        conditions.append(CaseCandidate.source == source)
    keyword_filter = keyword_condition(
        (CaseCandidate.raw_question, CaseCandidate.note), keyword
    )
    if keyword_filter is not None:
        conditions.append(keyword_filter)
    total = (
        await db.execute(select(func.count()).select_from(CaseCandidate).where(*conditions))
    ).scalar_one()
    rows = (
        await db.execute(
            select(CaseCandidate)
            .where(*conditions)
            .order_by(CaseCandidate.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).scalars().all()
    return Page[CandidateOut](
        items=[CandidateOut.model_validate(row) for row in rows],
        total=int(total),
        page=page,
        page_size=page_size,
    )


@router.post(
    "",
    response_model=CandidateOut,
    summary="登记候选用例",
    dependencies=[Depends(require_permission("candidate:triage"))],
)
async def create_candidate(
    payload: CandidateCreate,
    db: AsyncSession = Depends(get_db),
    operator: str = Depends(get_current_operator),
) -> CandidateOut:
    dedupe = payload.dedupe_hash or _dedupe_hash(payload.raw_question, payload.context)
    # B-06：创建候选时校验并归一 draft（拒绝非法 case_type / 合约字段，剥离受控列）。
    draft = normalize_candidate_draft(payload.draft, raw_question=payload.raw_question)
    exists = (
        await db.execute(
            select(CaseCandidate.id).where(CaseCandidate.dedupe_hash == dedupe)
        )
    ).scalar_one_or_none()
    if exists:
        raise ConflictError("相同问题与上下文的候选已存在")
    candidate = CaseCandidate(
        **payload.model_dump(exclude={"dedupe_hash", "draft"}),
        draft=draft,
        dedupe_hash=dedupe,
        reviewed_by=operator if draft else None,
    )
    db.add(candidate)
    await db.commit()
    await db.refresh(candidate)
    return CandidateOut.model_validate(candidate)


@router.get("/{candidate_id}", response_model=CandidateOut, summary="候选详情")
async def get_candidate(
    candidate_id: int, db: AsyncSession = Depends(get_db)
) -> CandidateOut:
    return CandidateOut.model_validate(await _get_candidate(db, candidate_id))


@router.patch(
    "/{candidate_id}",
    response_model=CandidateOut,
    summary="分诊候选",
    dependencies=[Depends(require_permission("candidate:triage"))],
)
async def update_candidate(
    candidate_id: int,
    payload: CandidateUpdate,
    db: AsyncSession = Depends(get_db),
    operator: str = Depends(get_current_operator),
) -> CandidateOut:
    candidate = await _get_candidate_for_update(db, candidate_id)
    # A2-04：区分在途审批状态——PENDING 仍完全锁定；仅 CHANGES_REQUESTED 时允许
    # 修改 draft / note 以打通 request_changes → PATCH draft → resubmit 闭环，
    # 但状态变更仍被拒绝（拒绝 / 转正 / 新转交由在途锁在各自入口阻止）。
    # R1-06：持候选行锁后单次 FOR UPDATE 读取全部在途审批，实时判断 PENDING /
    # CHANGES_REQUESTED，消除双查询窗口竞态；先候选后审批与 resubmit 同锁序。
    pending_approval, changes_requested = await lock_candidate_inflight_approvals(
        db, int(candidate_id)
    )
    if pending_approval:
        raise ConflictError("该候选已转交开发审批中，请等待审批或先撤回")
    updates = payload.model_dump(exclude_unset=True)
    # B-06：更新候选草稿时同样执行 CaseCreate 归一校验与受控字段剥离。
    if "draft" in updates and updates["draft"] is not None:
        updates["draft"] = normalize_candidate_draft(
            updates["draft"], raw_question=candidate.raw_question
        )
    if changes_requested and "status" in updates:
        raise ConflictError(
            "候选转交已退回修改，请仅修改草稿或备注后重新提交，暂不允许修改状态"
        )
    if "status" in updates:
        if updates["status"] == "PROMOTED":
            raise ValidationError("转正请使用 /candidates/{id}/promote 接口")
        if candidate.status == "PROMOTED" or candidate.promoted_case_id is not None:
            raise ConflictError("已转正的候选不可修改状态")
    for key, value in updates.items():
        setattr(candidate, key, value)
    candidate.reviewed_by = operator
    await db.commit()
    await db.refresh(candidate)
    return CandidateOut.model_validate(candidate)


@router.post(
    "/{candidate_id}/reject",
    response_model=CandidateOut,
    summary="拒绝候选",
    dependencies=[Depends(require_permission("candidate:triage"))],
)
async def reject_candidate(
    candidate_id: int,
    note: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    operator: str = Depends(get_current_operator),
) -> CandidateOut:
    candidate = await _get_candidate_for_update(db, candidate_id)
    if candidate.status == "PROMOTED" or candidate.promoted_case_id is not None:
        raise ConflictError("已转正的候选不能拒绝")
    await _assert_no_inflight_candidate_transfer(db, candidate_id)
    candidate.status = "REJECTED"
    candidate.note = note or candidate.note
    candidate.reviewed_by = operator
    await db.commit()
    await db.refresh(candidate)
    return CandidateOut.model_validate(candidate)


@router.post(
    "/{candidate_id}/promote",
    response_model=CandidatePromoteOut,
    summary="候选转正为测试用例",
    dependencies=[Depends(require_permission("candidate:promote"))],
)
async def promote_candidate(
    candidate_id: int,
    payload: CandidatePromoteRequest,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> CandidatePromoteOut:
    operator = user.username
    candidate = (
        await db.execute(
            select(CaseCandidate)
            .where(CaseCandidate.id == candidate_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if candidate is None:
        raise NotFoundError("候选用例不存在")
    if candidate.status == "PROMOTED" or candidate.promoted_case_id is not None:
        raise ConflictError("候选已转正，不能重复转正")
    if candidate.status == "REJECTED":
        raise ValidationError("已拒绝的候选不能转正")
    await _assert_no_inflight_candidate_transfer(db, candidate.id)

    data = dict(candidate.draft or {})
    data.update(payload.case or {})
    data.setdefault("case_type", "SINGLE")
    data.setdefault("name", candidate.raw_question[:200])
    data.setdefault("description", candidate.raw_question)
    if data["case_type"] == "SINGLE":
        data.setdefault("query", candidate.raw_question)
    if payload.code:
        data["code"] = payload.code
    if payload.name:
        data["name"] = payload.name
    data.setdefault("environment_id", candidate.environment_id)
    if not data.get("code"):
        data["code"] = f"CAND-{candidate.id:05d}"
    if not data.get("name"):
        raise ValidationError("转正用例必须提供名称")

    await _ensure_case_code_available(db, data["code"])

    # R2-A11：与 create_case 共用自定义字段归一（默认值 + 未知键/必填/类型/选项校验）
    # 与引用归属校验，避免候选转正绕过闸门写入不可编辑用例。
    field_defs = await field_service.list_field_definitions(
        db, include_deleted=True, project_id=current_project_id()
    )
    active_field_keys = {
        field.key for field in field_defs if field.deleted_at is None
    }
    raw_custom_fields = data.get("custom_fields")
    if raw_custom_fields is not None and not isinstance(raw_custom_fields, dict):
        raise ValidationError("custom_fields 必须是对象")
    incoming_custom_keys = {
        key for key in (raw_custom_fields or {}) if key in active_field_keys
    }
    data["custom_fields"] = await _normalize_custom_fields(
        db,
        raw_custom_fields,
        case_type=str(data.get("case_type") or "SINGLE"),
        apply_defaults=True,
        field_defs=field_defs,
        incoming_keys=incoming_custom_keys,
    )
    try:
        validated = CaseCreate(**data)
    except PydanticValidationError as exc:
        raise ValidationError(f"转正用例字段校验失败: {exc.errors()[0].get('msg', exc)}") from exc
    case_data = validated.model_dump()
    explicit_fields = set((candidate.draft or {}).keys()) | set(
        (payload.case or {}).keys()
    )
    # B-01/B-03：先按调用方显式传入字段执行 RBAC（与 create_case / import_cases
    # 同口径），再清空非 APPROVED 状态不得携带的冻结版本，禁止用 PENDING 掩盖伪造冻结。
    _enforce_case_workflow_rbac(
        user, case_data, explicit_fields=explicit_fields
    )
    if str(case_data.get("review_status") or "").upper() in {"PENDING", "REJECTED"}:
        case_data["dataset_version"] = None
        case_data["reviewed_by"] = None
    await _validate_references(db, case_data, user=user)
    _validate_strategy(case_data)
    ensure_review_gate(case_data)
    case = TestCase(**case_data)
    current_pid = current_project_id()
    if current_pid is not None:
        case.project_id = int(current_pid)
    case.current_version = 1
    case.created_by = operator
    case.updated_by = operator
    case.origin_type = "MINED_FROM_TRACE"
    case.case_tier = (
        "QA_BASELINE" if current_project_stage_var.get() == "QA" else "DEV_WORKING"
    )
    db.add(case)
    await db.flush()
    # R-03：PENDING/REJECTED 不得携带冻结 dataset_version（与 create_case/import_cases 同口径）。
    if str(case.review_status or "").upper() in {"PENDING", "REJECTED"}:
        await _persist_cleared_dataset_version(db, case)
    await _add_revision(db, case, RevisionChangeType.CREATE, operator, "候选转正创建")
    await refresh_template_refs(db)
    candidate.status = "PROMOTED"
    candidate.promoted_case_id = case.id
    candidate.reviewed_by = operator
    await db.commit()
    await db.refresh(case)
    return CandidatePromoteOut(
        candidate_id=candidate.id, case_id=case.id, case_code=case.code
    )
