"""用例流转领域服务：QA → Dev 拉取/同步、Dev → QA 四道门禁晋级。

这是全系统唯一允许在同一 ``AgentDomain`` 下做跨项目快照复制的受控服务。
所有跨空间读写都在短 ``open_bypass_session()`` 事务内完成，并在落库前校验：

* ``source_project.domain_id == target_project.domain_id``；
* 操作人在对应项目拥有所需权限；
* 快照中的环境 / Prompt 引用会按目标空间 code 重新映射，避免跨项目悬空外键。
"""

from __future__ import annotations

import difflib
import uuid
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any

from fastapi import HTTPException
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from agent_eval.core.asset_scope import diagnose_missing_l2_codes, resolve_l2_by_code
from agent_eval.core.audit import sanitize_audit_detail, write_audit
from agent_eval.core.authz import is_platform_admin
from agent_eval.core.context import (
    CurrentUser,
    current_domain_code_var,
    current_project_stage_var,
)
from agent_eval.core.exceptions import (
    AppError,
    ApprovalSourceStaleError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    ValidationError,
)
from agent_eval.core.logging import get_logger
from agent_eval.core.permissions import (
    PermissionCode,
)
from agent_eval.core.project_scope import compute_project_permissions
from agent_eval.core.search import (
    json_array_keyword_condition,
    keyword_condition,
    split_keywords,
)
from agent_eval.core.secret_masker import mask_nested
from agent_eval.db.base import now
from agent_eval.db.session import open_bypass_session
from agent_eval.models.approval import ApprovalRequest
from agent_eval.models.candidate import Caliber, CaseCandidate
from agent_eval.models.capability import Capability
from agent_eval.models.enums import ApprovalKind, ExecutionStatus
from agent_eval.models.environment import Environment
from agent_eval.models.execution import ExecutionRecord
from agent_eval.models.gold_query import GoldQuery
from agent_eval.models.model_config import ModelConfig
from agent_eval.models.prompt_template import PromptTemplate
from agent_eval.models.test_case import TestCase, TestCaseRevision
from agent_eval.models.workspace import AgentDomain, Project
from agent_eval.schemas.case_flow import (
    PromotionDetail,
    PromotionEvidenceTrace,
    PromotionList,
    PromotionOut,
    PullItemResult,
    PullResult,
    UpstreamCaseItem,
    UpstreamCaseList,
    UpstreamDiff,
    UpstreamUpdateItem,
)
from agent_eval.services.approvals.handlers.base import (
    canonical_hash,
    inactive_scope_reason,
    redact_payload,
)
from agent_eval.services.capability.placeholders import redact_secrets
from agent_eval.services.revision.refs import refresh_template_refs
from agent_eval.services.revision.snapshot import (
    SNAPSHOT_FIELDS,
    STAGE_LOCAL_FIELDS,
    build_snapshot,
    diff_snapshots,
    review_invalidated,
)
from agent_eval.services.storage.hydrate import hydrate_execution_detail
from agent_eval.services.templating.engine import render_text

CASE_FLOW_PULL = PermissionCode.CASE_FLOW_PULL.value
CASE_FLOW_PROMOTE_SUBMIT = PermissionCode.CASE_FLOW_PROMOTE_SUBMIT.value
CASE_FLOW_PROMOTE_APPROVE = PermissionCode.CASE_FLOW_PROMOTE_APPROVE.value

GATE3_WINDOW_DAYS = 14
_SIMILAR_THRESHOLD = 0.62

logger = get_logger(__name__)

#: ARCH-009：用例流转审批单统一落在 ``approval_request``（唯一审批表）。
_CASE_FLOW_KINDS: tuple[str, ...] = (
    ApprovalKind.CASE_PROMOTION.value,
    ApprovalKind.CASE_TRANSFER.value,
)

#: ARCH-009 Clean-Slate：用例流转直接使用统一 8 状态，不再保留旧状态映射层。


def _flow_lineage_expr():
    """把 ``detail_json.lineage_key`` 提升为可比较的 SQL 字符串表达式。"""
    return ApprovalRequest.detail_json["lineage_key"].as_string()


#: 候选转交在途审批状态（R3-A06 / A2-04）：PENDING 与 CHANGES_REQUESTED 均视为在途，
#: 禁止在审批未终态前并行转正 / 拒绝 / 重复转交；其中 CHANGES_REQUESTED 允许申请人
#: 修改候选 draft / note 后重新提交，但 PENDING 仍禁止任何修改。
_CANDIDATE_INFLIGHT_APPROVAL_STATUSES: tuple[str, ...] = ("PENDING", "CHANGES_REQUESTED")
_CANDIDATE_PENDING_APPROVAL_STATUSES: tuple[str, ...] = ("PENDING",)
_CANDIDATE_CHANGES_REQUESTED_APPROVAL_STATUSES: tuple[str, ...] = ("CHANGES_REQUESTED",)


def _candidate_flow_approval_condition(candidate_id: int):
    """统一候选审批定位口径：以 ``detail_json.source_candidate_id`` 为主，兼容历史行。"""
    return or_(
        ApprovalRequest.detail_json["source_candidate_id"].as_integer() == int(candidate_id),
        and_(
            ApprovalRequest.resource_type == "case_candidate",
            ApprovalRequest.resource_id == int(candidate_id),
        ),
    )


async def _candidate_approval_id_in_statuses(
    db: AsyncSession, candidate_id: int, statuses: tuple[str, ...]
) -> int | None:
    found = await db.scalar(
        select(ApprovalRequest.id)
        .where(
            ApprovalRequest.kind.in_(_CASE_FLOW_KINDS),
            _candidate_flow_approval_condition(candidate_id),
            ApprovalRequest.status.in_(statuses),
        )
        .limit(1)
    )
    return int(found) if found is not None else None


async def candidate_inflight_approval_id(
    db: AsyncSession, candidate_id: int
) -> int | None:
    """返回候选在途转交流转审批单 ID（PENDING 或 CHANGES_REQUESTED，无则 None）。"""
    return await _candidate_approval_id_in_statuses(
        db, candidate_id, _CANDIDATE_INFLIGHT_APPROVAL_STATUSES
    )


async def candidate_pending_approval_id(
    db: AsyncSession, candidate_id: int
) -> int | None:
    """返回候选处于 PENDING（待审批锁）的流转审批单 ID（无则 None）。"""
    return await _candidate_approval_id_in_statuses(
        db, candidate_id, _CANDIDATE_PENDING_APPROVAL_STATUSES
    )


async def candidate_changes_requested_approval_id(
    db: AsyncSession, candidate_id: int
) -> int | None:
    """返回候选处于 CHANGES_REQUESTED（允许改草稿重提）的流转审批单 ID。"""
    return await _candidate_approval_id_in_statuses(
        db, candidate_id, _CANDIDATE_CHANGES_REQUESTED_APPROVAL_STATUSES
    )


async def lock_candidate_row_for_update(
    db: AsyncSession, candidate_id: int
) -> CaseCandidate | None:
    """R1-06：统一候选 → 审批加锁顺序，先锁候选行并刷新 identity map。"""
    return (
        await db.execute(
            select(CaseCandidate)
            .where(CaseCandidate.id == int(candidate_id))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


def candidate_id_for_approval(row: Any) -> int | None:
    """NEW-01：从 CASE 流转/候选转正审批单定位关联的候选 ID。"""
    kind = str(getattr(row, "kind", "") or "")
    if kind not in _CASE_FLOW_KINDS:
        return None
    value = getattr(row, "source_candidate_id", None)
    if value is None:
        detail = getattr(row, "detail_json", None)
        if isinstance(detail, dict):
            value = detail.get("source_candidate_id")
    if value is None and str(getattr(row, "resource_type", "") or "") == "case_candidate":
        value = getattr(row, "resource_id", None)
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


async def prelock_candidate_for_approval(
    db: AsyncSession, approval: Any
) -> int | None:
    """NEW-01：锁定审批单关联的候选行，保证全局锁序恒为 候选行 → 审批行。"""
    candidate_id = candidate_id_for_approval(approval)
    if candidate_id is None:
        return None
    await lock_candidate_row_for_update(db, candidate_id)
    return candidate_id


@asynccontextmanager
async def _case_flow_session(session: AsyncSession | None):
    """NEW-01：允许调用方复用同一事务会话，避免跨会话持锁造成自锁。"""
    if session is not None:
        yield session
        return
    async with open_bypass_session() as opened:
        yield opened


async def lock_candidate_inflight_approvals(
    db: AsyncSession, candidate_id: int
) -> tuple[bool, bool]:
    """R1-06：持有候选行锁后，用单次 ``FOR UPDATE`` 读取全部在途审批状态。

    返回 ``(has_pending, has_changes_requested)``，消除 PENDING 与
    CHANGES_REQUESTED 两次普通查询之间的 TOCTOU 窗口。
    """
    rows = (
        await db.execute(
            select(ApprovalRequest.id, ApprovalRequest.status)
            .where(
                ApprovalRequest.kind.in_(_CASE_FLOW_KINDS),
                _candidate_flow_approval_condition(candidate_id),
                ApprovalRequest.status.in_(_CANDIDATE_INFLIGHT_APPROVAL_STATUSES),
            )
            .order_by(ApprovalRequest.id.asc())
            .with_for_update()
        )
    ).all()
    statuses = {str(row[1]).upper() for row in rows}
    return "PENDING" in statuses, "CHANGES_REQUESTED" in statuses


def _new_flow_approval(
    *,
    source: Project,
    target: Project,
    direction: str,
    source_case_id: int | None,
    source_candidate_id: int | None,
    lineage: str | None,
    attached_trace_uid: str | None,
    source_revision_version: int,
    source_snapshot: dict[str, Any],
    target_case_id: int | None,
    action_type: str,
    passed: bool,
    gate_report: dict[str, Any],
    evidence_snapshot: dict[str, Any] | None,
    submit_note: str | None,
    submitted_by: str,
    requested_by_id: int | None,
    title: str,
    summary: str,
) -> ApprovalRequest:
    kind = (
        ApprovalKind.CASE_PROMOTION.value
        if direction == "DEV_TO_QA"
        else ApprovalKind.CASE_TRANSFER.value
    )
    dedupe = (
        f"CASE_FLOW:D:{source.domain_id}:L:{lineage}"
        if lineage
        else f"CASE_FLOW:CAND:{source_candidate_id}"
    )
    return ApprovalRequest(
        kind=kind,
        category="CASE",
        status="PENDING" if passed else "FAILED_PRECONDITION",
        target_scope="PROJECT",
        source_domain_id=source.domain_id,
        source_project_id=source.id,
        target_domain_id=target.domain_id,
        target_project_id=target.id,
        resource_type="test_case" if source_case_id is not None else "case_candidate",
        # R3-A06：候选无已转正源用例时写入有效候选 ID（同时 detail_json 保留 source_candidate_id），
        # 避免 resource_id=NULL 导致在途查询与行锁失效。
        resource_id=source_case_id if source_case_id is not None else source_candidate_id,
        resource_code=str(source_snapshot.get("code") or "") or None,
        result_resource_id=target_case_id,
        source_version=source_revision_version,
        title=title[:255],
        summary=summary[:4000],
        submit_note=submit_note,
        # A-03：审批单冻结提交时快照摘要，执行持源用例行锁后可复核是否发生内容漂移。
        source_hash=canonical_hash(redact_payload(source_snapshot)),
        requested_by_id=requested_by_id,
        requested_by_name=submitted_by,
        dedupe_key=dedupe,
        detail_json=redact_payload(
            {
                "direction": direction,
                "action_type": action_type,
                "lineage_key": lineage,
                "source_candidate_id": source_candidate_id,
                "attached_trace_uid": attached_trace_uid,
                "source_snapshot": source_snapshot,
                "gate_report": gate_report,
                "evidence_snapshot": evidence_snapshot,
            }
        ),
    )



# ---------------------------------------------------------------------- #
# 权限与项目边界
# ---------------------------------------------------------------------- #
def _scope_allows(scopes: frozenset[str] | None, permission: str) -> bool:
    # Fail-Closed：空 scopes 不授予任何权限。
    if not scopes or "*" in scopes:
        return False
    return any(
        scope == permission or (scope.endswith(":*") and permission.startswith(scope[:-1]))
        for scope in scopes
    )


async def _project_permissions(
    db: AsyncSession, user: CurrentUser, project_id: int
) -> frozenset[str]:
    """项目权限唯一真相源：委托 ``project_scope.compute_project_permissions``（ARCH-001 §3.3）。

    三层并集（直属 ProjectMember ∪ DomainMember 按 stage 派生）由核心引擎统一计算；
    非成员（Fail-Closed 403）在此收敛为空集合，由调用方按权限码判定。
    """
    project = await db.get(Project, project_id)
    if project is None:
        return frozenset()
    try:
        perms, _ = await compute_project_permissions(db, user, project)
    except HTTPException:
        return frozenset()
    return perms


async def _require_project_permission(
    db: AsyncSession, user: CurrentUser, project_id: int, code: str
) -> None:
    perms = await _project_permissions(db, user, project_id)
    if code not in perms:
        raise ForbiddenError(f"缺少项目权限 {code}")


async def _require_target_maintainer(
    db: AsyncSession,
    user: CurrentUser,
    target_project_id: int,
    *,
    label: str = "目标项目",
) -> None:
    """评审必须发生在流转目标项目，且角色为 PROJECT_MAINTAINER 及以上。"""
    # ARCH-001 §3.3：彻底清除角色名硬编码——以 case_flow:promote_approve 权限码为准，
    # 域派生角色（DOMAIN_QA_LEAD / DOMAIN_DEV_LEAD / DOMAIN_OWNER）与自定义角色均可发起与审批流转。
    await _require_project_permission(
        db, user, target_project_id, CASE_FLOW_PROMOTE_APPROVE
    )


async def _require_domain_pair(
    db: AsyncSession, source_project_id: int, target_project_id: int
) -> tuple[Project, Project]:
    source = await db.get(Project, source_project_id)
    target = await db.get(Project, target_project_id)
    if source is None or target is None:
        raise NotFoundError("源项目或目标项目不存在")
    if source.domain_id != target.domain_id:
        raise ForbiddenError("仅允许同一 AgentDomain 内的跨空间用例流转")
    domain = await db.get(AgentDomain, source.domain_id)
    if domain is None or not domain.is_active:
        raise ForbiddenError("项目或所属业务域已停用")
    return source, target


async def _qa_project_for(db: AsyncSession, domain_id: int) -> Project:
    project = (
        await db.execute(
            select(Project)
            .where(
                Project.domain_id == domain_id,
                Project.stage == "QA",
                Project.is_active.is_(True),
            )
            .order_by(Project.id)
            .limit(1)
        )
    ).scalar_one_or_none()
    if project is None:
        raise ValidationError("当前业务域缺少可用的 QA 项目")
    return project


async def _dev_project_for(db: AsyncSession, domain_id: int) -> Project:
    project = (
        await db.execute(
            select(Project)
            .where(
                Project.domain_id == domain_id,
                Project.stage == "DEV",
                Project.is_active.is_(True),
            )
            .order_by(Project.id)
            .limit(1)
        )
    ).scalar_one_or_none()
    if project is None:
        raise ValidationError("当前业务域缺少可用的 DEV 项目")
    return project


async def _load_transfer_pair(
    db: AsyncSession, source_project_id: int
) -> tuple[Project, Project, str]:
    """返回 (source, target, direction)，按源项目阶段自动判定目标。"""
    source = await db.get(Project, source_project_id)
    if source is None:
        raise NotFoundError("源项目不存在")
    if source.stage == "DEV":
        target = await _qa_project_for(db, source.domain_id)
        direction = "DEV_TO_QA"
    elif source.stage == "QA":
        target = await _dev_project_for(db, source.domain_id)
        direction = "QA_TO_DEV"
    else:
        raise ValidationError("仅 DEV / QA 项目可以发起用例流转")
    await _require_domain_pair(db, source.id, target.id)
    return source, target, direction


async def _load_dev_scope(
    db: AsyncSession, dev_project_id: int
) -> tuple[Project, Project]:
    dev = await db.get(Project, dev_project_id)
    if dev is None:
        raise NotFoundError("开发项目不存在")
    if dev.stage != "DEV":
        raise ValidationError("仅 DEV 项目可以拉取或提交晋级")
    qa = await _qa_project_for(db, dev.domain_id)
    await _require_domain_pair(db, dev.id, qa.id)
    return dev, qa


# ---------------------------------------------------------------------- #
# 快照与引用重映射
# ---------------------------------------------------------------------- #
async def _latest_snapshot(db: AsyncSession, case: TestCase) -> dict[str, Any]:
    revision = (
        await db.execute(
            select(TestCaseRevision).where(
                TestCaseRevision.case_id == case.id,
                TestCaseRevision.version == case.current_version,
            )
        )
    ).scalar_one_or_none()
    if revision is not None and isinstance(revision.snapshot, dict):
        snapshot = dict(revision.snapshot)
    else:
        snapshot = build_snapshot(case)
    gold_queries = await _portable_gold_queries(db, case.id)
    if gold_queries:
        # 仅当确有取证记录时才扫描环境密钥做二次脱敏（兼容历史明文），
        # 避免列表/对比接口逐用例解密全部环境变量。
        gold_queries = await _portable_gold_queries(
            db, case.id, secret_values=await _collect_env_secret_values(db)
        )
    snapshot["gold_queries"] = gold_queries
    return snapshot


async def _collect_env_secret_values(db: AsyncSession) -> set[str]:
    """收集当前会话可见环境（含用例绑定环境）的密钥变量值。

    跨项目晋级快照会对历史存量 GoldQuery 做二次脱敏，防止旧的明文密钥
    随快照扩散到目标项目；无法解密的环境直接跳过，不阻断晋级流程。
    """
    from agent_eval.services.adapter.target_api import EnvContext

    secret_values: set[str] = set()
    try:
        rows = (
            (
                await db.execute(
                    select(Environment).options(selectinload(Environment.variables))
                )
            )
            .scalars()
            .all()
        )
    except Exception:
        return secret_values
    for env in rows:
        try:
            secret_values |= EnvContext.from_orm(env).secret_values
        except Exception:
            continue
    return secret_values


async def _portable_gold_queries(
    db: AsyncSession, case_id: int, *, secret_values: set[str] | None = None
) -> list[dict[str, Any]]:
    """把源用例的取证 SQL 结果转成可跨项目迁移的便携结构（剔除自增 ID/项目 ID）。

    R2 FINAL-14：``query_text`` / ``template_params`` / ``rows`` 再次脱敏，
    兼容修复前已落库的历史明文密钥，避免随快照跨项目扩散。
    """
    rows = (
        await db.execute(
            select(GoldQuery)
            .where(GoldQuery.case_id == case_id, GoldQuery.is_active.is_(True))
            .order_by(GoldQuery.id)
        )
    ).scalars().all()
    if not rows:
        return []
    secrets = secret_values or set()
    capability_ids = {int(row.capability_id) for row in rows if row.capability_id}
    capabilities: dict[int, Capability] = {}
    if capability_ids:
        capabilities = {
            int(item.id): item
            for item in (
                await db.execute(
                    select(Capability).where(Capability.id.in_(capability_ids))
                )
            ).scalars().all()
        }
    portable: list[dict[str, Any]] = []
    for row in rows:
        capability = capabilities.get(int(row.capability_id)) if row.capability_id else None
        portable.append(
            {
                "capability_key": capability.key if capability is not None else None,
                "capability_version": row.capability_version,
                "origin": row.origin,
                "fact_ids": row.fact_ids,
                "template_params": redact_secrets(row.template_params, secrets),
                "query_text": redact_secrets(row.query_text, secrets),
                "columns": row.columns,
                "rows": redact_secrets(row.rows, secrets),
                "row_count": int(row.row_count or 0),
                "truncated": bool(row.truncated),
                "executor_version": row.executor_version,
                "executed_at": (
                    row.executed_at.isoformat(timespec="seconds")
                    if row.executed_at is not None
                    else None
                ),
            }
        )
    return portable


async def _sync_transferred_gold_queries(
    db: AsyncSession,
    snapshot: dict[str, Any],
    target_case: TestCase,
    target_project: Project,
) -> None:
    """审批合入时在目标项目对齐源用例的 GoldQuery 证据。

    - 仅以目标空间 active 记录作为去重基线；
    - 同签名命中时刷新 rows/columns/fact_ids 等取证结果；
    - 源快照中已不存在的旧记录在目标空间置为 inactive。
    """
    items = snapshot.get("gold_queries")
    if not isinstance(items, list):
        return
    existing = (
        await db.execute(
            select(GoldQuery).where(
                GoldQuery.case_id == target_case.id,
                GoldQuery.is_active.is_(True),
            )
        )
    ).scalars().all()
    by_signature = {
        (row.origin, row.query_text, row.capability_version): row for row in existing
    }
    kept_signatures: set[tuple[Any, Any, Any]] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        origin = str(item.get("origin") or "CAPABILITY")
        query_text = item.get("query_text")
        capability_version = item.get("capability_version")
        signature = (origin, query_text, capability_version)
        kept_signatures.add(signature)

        capability_id = None
        capability_key = item.get("capability_key")
        if capability_key:
            capability = await resolve_l2_by_code(
                db,
                Capability,
                Capability.key,
                str(capability_key),
                project_id=target_project.id,
                domain_id=target_project.domain_id,
            )
            capability_id = capability.id if capability is not None else None

        row = by_signature.get(signature)
        if row is not None:
            row.capability_id = capability_id
            row.fact_ids = item.get("fact_ids")
            row.template_params = item.get("template_params")
            row.columns = item.get("columns")
            row.rows = item.get("rows")
            row.row_count = int(item.get("row_count") or 0)
            row.truncated = bool(item.get("truncated"))
            row.executor_version = item.get("executor_version")
            row.is_active = True
            continue
        db.add(
            GoldQuery(
                project_id=target_project.id,
                case_id=target_case.id,
                capability_id=capability_id,
                capability_version=capability_version,
                origin=origin,
                fact_ids=item.get("fact_ids"),
                template_params=item.get("template_params"),
                query_text=query_text,
                columns=item.get("columns"),
                rows=item.get("rows"),
                row_count=int(item.get("row_count") or 0),
                truncated=bool(item.get("truncated")),
                executor_version=item.get("executor_version"),
                is_active=True,
            )
        )
    for signature, row in by_signature.items():
        if signature not in kept_signatures:
            row.is_active = False


def _ensure_lineage(case: TestCase) -> str:
    if not case.lineage_key:
        case.lineage_key = uuid.uuid4().hex
    return case.lineage_key


async def _unique_case_code(
    db: AsyncSession,
    project_id: int,
    desired: str,
    *,
    exclude_case_id: int | None = None,
) -> str:
    base = (desired or "PULLED-CASE").strip()[:50] or "PULLED-CASE"
    candidate = base
    suffix = 2
    while True:
        stmt = select(TestCase.id).where(
            TestCase.project_id == project_id, TestCase.code == candidate
        )
        if exclude_case_id is not None:
            stmt = stmt.where(TestCase.id != exclude_case_id)
        if await db.scalar(stmt) is None:
            return candidate
        suffix += 1
        candidate = f"{base}-{suffix}"


async def _remap_references(
    db: AsyncSession, snapshot: dict[str, Any], target_project_id: int
) -> dict[str, Any]:
    """把快照中的环境 / Prompt 引用映射到目标空间同 code 资产。"""
    data = dict(snapshot)
    target_project = await db.get(Project, target_project_id)
    target_domain_id = target_project.domain_id if target_project is not None else None
    env_id = data.get("environment_id")
    if env_id is not None:
        env = await db.get(Environment, int(env_id))
        target_env = None
        if env is not None:
            env_conditions = [
                Environment.project_id == target_project_id,
                Environment.code == env.code,
                Environment.is_archived.is_(False),
            ]
            if target_project is not None and target_project.stage == "QA":
                # 映射到 QA 时仅允许绑定共享环境：DEV 个人 / 私有环境永不带入 QA
                env_conditions.append(Environment.visibility == "SHARED")
            target_env = (
                await db.execute(
                    select(Environment)
                    .where(*env_conditions)
                    .limit(1)
                )
            ).scalar_one_or_none()
        data["environment_id"] = target_env.id if target_env is not None else None

    for field, strategy_field, version_field in (
        ("simulator_template_id", "simulator_template_strategy", "simulator_template_version"),
        ("judge_template_id", "judge_template_strategy", "judge_template_version"),
    ):
        template_id = data.get(field)
        if template_id is None:
            continue
        template = await db.get(PromptTemplate, int(template_id))
        target_template = None
        if template is not None:
            if template.project_id is None:
                # B-06：DOMAIN / PLATFORM 共享模板跨阶段保持引用，但共享模板必须属于
                # 目标业务域或为平台共享（project_id/domain_id 均为空），拒绝跨域共享资产 ID。
                if template.domain_id is not None and (
                    target_domain_id is None
                    or int(template.domain_id) != int(target_domain_id)
                ):
                    raise ValidationError(
                        f"模拟器 / 裁判模板 {template.code} 属于其他业务域，禁止跨域引用"
                    )
                target_template = template
            else:
                target_template = await resolve_l2_by_code(
                    db,
                    PromptTemplate,
                    PromptTemplate.code,
                    template.code,
                    project_id=target_project_id,
                    domain_id=target_domain_id,
                )
        if target_template is None:
            data[field] = None
            data[strategy_field] = "LATEST"
            data[version_field] = None
        else:
            data[field] = target_template.id

    raw_model_ids = data.get("judge_model_ids")
    if isinstance(raw_model_ids, list) and raw_model_ids:
        remapped_models: list[int] = []
        for raw_mid in raw_model_ids:
            try:
                mid = int(raw_mid)
            except (TypeError, ValueError):
                continue
            model = await db.get(ModelConfig, mid)
            if model is None:
                continue
            if model.project_id is None:
                # B-06：共享模型必须属于目标业务域或为平台共享，拒绝跨域共享模型 ID。
                if model.domain_id is not None and (
                    target_domain_id is None
                    or int(model.domain_id) != int(target_domain_id)
                ):
                    raise ValidationError(
                        f"裁判模型 {model.code} 属于其他业务域，禁止跨域引用"
                    )
                remapped_models.append(int(model.id))
            else:
                target_model = await resolve_l2_by_code(
                    db,
                    ModelConfig,
                    ModelConfig.code,
                    model.code,
                    project_id=target_project_id,
                    domain_id=target_domain_id,
                )
                if target_model is not None:
                    remapped_models.append(int(target_model.id))
        data["judge_model_ids"] = remapped_models
    return data


#: 本地层字段：UPDATE 合并时由目标阶段自行维护，不被对端快照覆盖
_PRESERVED_LOCAL_FIELDS: tuple[str, ...] = (
    "review_status",
    "status",
    "owner",
    "dataset_version",
    "snapshot_id",
    "dedupe_hash",
    "environment_id",
)


def _apply_snapshot(
    case: TestCase,
    snapshot: dict[str, Any],
    *,
    include_code: bool = False,
    preserve_local: bool = True,
) -> None:
    """把快照字段写入用例。

    ``preserve_local=True``（UPDATE 合并默认）保留目标阶段的本地层字段（评审状态、用例状态、
    负责人、数据集版本、快照 / 查重标识、环境绑定），仅同步业务语义；首次 CREATE 可传 ``False``。
    """
    preserved = set(_PRESERVED_LOCAL_FIELDS) if preserve_local else set()
    for field in SNAPSHOT_FIELDS:
        if field == "code" and not include_code:
            continue
        if field in preserved:
            continue
        if field in snapshot and hasattr(case, field):
            setattr(case, field, snapshot[field])


# ---------------------------------------------------------------------- #
# 四道门禁
# ---------------------------------------------------------------------- #
def _gate(
    index: int,
    key: str,
    name: str,
    issues: list[str],
    *,
    warnings: list[str] | None = None,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "index": index,
        "key": key,
        "name": name,
        "passed": not issues,
        "issues": issues,
        "warnings": list(warnings or []),
        "details": details or {},
    }


def _gate_contract(case: TestCase) -> dict[str, Any]:
    issues: list[str] = []
    case_type = str(case.case_type or "SINGLE")
    if case_type == "SINGLE":
        if not (case.query or "").strip():
            issues.append("单轮用例必须填写 query")
    elif case_type == "STATIC_MULTI":
        if not case.turns:
            issues.append("静态多轮用例必须填写至少一轮 turns")
        else:
            for index, turn in enumerate(case.turns, start=1):
                if not isinstance(turn, dict) or not str(turn.get("query") or "").strip():
                    issues.append(f"静态多轮第 {index} 轮缺少 query")
    elif case_type == "DYNAMIC_MULTI":
        if not (case.user_goal or "").strip():
            issues.append("动态多轮用例必须填写 user_goal")
    else:
        issues.append(f"未知用例类型 {case_type}")

    if case.grading_mode == "ANSWER_CONTRACT":
        envelope = case.answer_envelope if isinstance(case.answer_envelope, dict) else {}
        if not envelope.get("must"):
            issues.append("答案契约模式必须至少填写一条 Must 事实")
        if not (case.as_of or "").strip():
            issues.append("答案契约模式必须冻结 as_of")
        if case.input_type and case.input_type != "CLEAR" and not case.response_contract:
            issues.append("非清晰输入必须提供 response_contract")
    elif not any(
        (
            case.expected_answer,
            case.expected_rules,
            case.turns,
            case.user_goal,
        )
    ):
        issues.append(
            "LEGACY 用例至少需要 expected_answer / expected_rules / turns / user_goal 之一"
        )
    return _gate(
        1,
        "CONTRACT",
        "契约完整性",
        issues,
        details={"case_type": case_type, "grading_mode": case.grading_mode},
    )


async def _gate_template_rules(
    db: AsyncSession,
    case: TestCase,
    source_project_id: int,
    *,
    target_project_id: int | None = None,
    target_domain_id: int | None = None,
) -> dict[str, Any]:
    issues: list[str] = []
    warnings: list[str] = []
    details: dict[str, Any] = {}

    for field, label in (
        ("simulator_template_id", "模拟器模板"),
        ("judge_template_id", "裁判模板"),
    ):
        template_id = getattr(case, field, None)
        if template_id is None:
            continue
        template = await db.get(PromptTemplate, int(template_id))
        if template is None:
            issues.append(f"{label}不存在")
            continue
        expected_type = "USER_SIMULATOR" if field.startswith("simulator") else "LLM_JUDGE"
        if template.template_type != expected_type:
            issues.append(f"{label}类型不匹配（应为 {expected_type}）")
        if template.project_id not in (None, source_project_id):
            issues.append(f"{label}不属于当前空间")
        strategy = getattr(
            case,
            "simulator_template_strategy" if field.startswith("simulator") else "judge_template_strategy",
            "LATEST",
        )
        version = getattr(
            case,
            "simulator_template_version" if field.startswith("simulator") else "judge_template_version",
            None,
        )
        if strategy == "PINNED" and not version:
            issues.append(f"{label}选择 PINNED 策略时必须指定版本号")
        details[label] = {
            "id": template.id,
            "code": template.code,
            "scope": "STAGE"
            if template.project_id is not None
            else ("DOMAIN" if template.domain_id is not None else "PLATFORM"),
        }
        # DEV_TO_QA Gate 2：DEV 独有 STAGE 模板必须在 QA 空间可解析到同 code。
        if (
            target_project_id is not None
            and template.project_id == source_project_id
        ):
            resolved = await resolve_l2_by_code(
                db,
                PromptTemplate,
                PromptTemplate.code,
                template.code,
                project_id=target_project_id,
                domain_id=target_domain_id,
            )
            if resolved is None:
                issues.append(
                    f"{label} {template.code} 为 DEV 独有模板，QA 空间无法按 code 解析到同编码模板"
                )
            else:
                warnings.append(
                    f"{label} {template.code} 将在 QA 空间解析为 {resolved.name}（id={resolved.id}），请确认内容对齐"
                )
                details[label]["target_template_id"] = resolved.id

    overrides = case.prompt_overrides
    if overrides is not None:
        if not isinstance(overrides, dict):
            issues.append("prompt_overrides 必须是对象")
        else:
            for key, value in overrides.items():
                if not isinstance(value, str):
                    issues.append(f"prompt_overrides.{key} 必须是字符串")
                    continue
                errors: list[str] = []
                render_text(value, {}, errors=errors)
                if errors:
                    issues.extend(f"prompt_overrides.{key}: {error}" for error in errors)
                    continue
                if "{{" in value:
                    variables = [
                        part.split("}}", 1)[0].strip()
                        for part in value.split("{{")[1:]
                    ]
                    if any(not item for item in variables):
                        issues.append(f"prompt_overrides.{key} 存在空的模板变量")

    rules = case.expected_rules
    if rules is not None:
        if not isinstance(rules, dict):
            issues.append("expected_rules 必须是对象")
        else:
            for key in ("amounts", "counts", "dates"):
                value = rules.get(key)
                if value is None:
                    continue
                if not isinstance(value, list):
                    issues.append(f"expected_rules.{key} 必须是数组")
                    continue
                for index, item in enumerate(value, start=1):
                    if not isinstance(item, dict):
                        issues.append(f"expected_rules.{key}[{index}] 必须是对象")
                    elif item.get("value") is None:
                        issues.append(f"expected_rules.{key}[{index}] 缺少 value")
            for key in ("must_contain", "must_not_contain"):
                value = rules.get(key)
                if value is not None and not isinstance(value, list):
                    issues.append(f"expected_rules.{key} 必须是数组")
            details["expected_rules_keys"] = sorted(rules)

    return _gate(
        2,
        "TEMPLATE_RULES",
        "模板与规则静态自检",
        issues,
        warnings=warnings,
        details=details,
    )


async def _gate_execution_evidence(
    db: AsyncSession, case: TestCase
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    cutoff = now() - timedelta(days=GATE3_WINDOW_DAYS)
    record = (
        await db.execute(
            select(ExecutionRecord)
            .where(
                ExecutionRecord.project_id == case.project_id,
                ExecutionRecord.case_id == case.id,
                ExecutionRecord.case_version == case.current_version,
                # R3：终态只能是既有 ExecutionStatus.PASS（"PASS"），严禁 "PASSED"。
                ExecutionRecord.status == ExecutionStatus.PASS.value,
                ExecutionRecord.finished_at.is_not(None),
                ExecutionRecord.finished_at >= cutoff,
            )
            .order_by(ExecutionRecord.finished_at.desc(), ExecutionRecord.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if record is None:
        return (
            _gate(
                3,
                "EXECUTION_EVIDENCE",
                "开发执行实证",
                [
                    f"近 {GATE3_WINDOW_DAYS} 天内未找到 case_version={case.current_version} "
                    '且 status="PASS" 的有效执行记录'
                ],
                details={"window_days": GATE3_WINDOW_DAYS, "case_version": case.current_version},
            ),
            None,
        )
    evidence = {
        "execution_id": record.id,
        "trace_uid": record.trace_uid,
        "total_score": record.total_score,
        "turns_used": record.turns_used,
        "latency_ms": record.latency_ms,
        "finished_at": record.finished_at.isoformat() if record.finished_at else None,
        "case_version": record.case_version,
        "status": record.status,
    }
    return (
        _gate(
            3,
            "EXECUTION_EVIDENCE",
            "开发执行实证",
            [],
            details={"window_days": GATE3_WINDOW_DAYS, **evidence},
        ),
        evidence,
    )


def _normalized_text(case: TestCase) -> str:
    parts = [
        case.name or "",
        case.query or "",
        case.expected_answer or "",
        case.user_goal or "",
        " ".join(case.tags or []),
    ]
    return " ".join(" ".join(part.split()).lower() for part in parts if part)


async def _gate_lineage_dedupe(
    db: AsyncSession,
    case: TestCase,
    target_project_id: int,
    *,
    source_project_id: int,
    target_label: str = "QA",
    operator: CurrentUser | None = None,
) -> dict[str, Any]:
    await _require_domain_pair(db, source_project_id, target_project_id)
    lineage = _ensure_lineage(case)
    paired = (
        await db.execute(
            select(TestCase)
            .where(
                TestCase.project_id == target_project_id,
                TestCase.lineage_key == lineage,
                TestCase.deleted_at.is_(None),
            )
            .order_by(TestCase.id)
            .limit(1)
        )
    ).scalar_one_or_none()

    issues: list[str] = []
    warnings: list[str] = []
    details: dict[str, Any] = {
        "lineage_key": lineage,
        "action_type": "UPDATE" if paired is not None else "CREATE",
        "target_case_id": paired.id if paired is not None else None,
        "target_version_at_submit": paired.current_version if paired is not None else None,
    }
    if paired is not None:
        details["target_snapshot_version"] = paired.current_version
        paired_snapshot = await _latest_snapshot(db, paired)
        source_snapshot = await _latest_snapshot(db, case)
        details["diff"] = diff_snapshots(paired_snapshot, source_snapshot)
        # ARCH-001 §4.3 防线 3：零语义变更拦截——剔除环境 / 版本 / tier 等本地字段后无实质变化则拒绝重复流转
        semantic_diff = semantic_diff_snapshots(paired_snapshot, source_snapshot)
        details["semantic_diff"] = semantic_diff
        if not semantic_diff:
            issues.append(
                "用例业务语义字段（提问 / 多轮脚本 / 预期答案 / 答案契约 / 规则 / 标签 / 变量 / 取数计划 / Prompt）"
                "相对目标空间既有版本无实质变化，禁止重复流转"
            )
        # P0-06 黄金集盲测：无 QA 读权的纯 DEV 调用方不得看到 QA_GOLDEN 目标快照与字段级 Diff
        if (
            paired.case_tier == "QA_GOLDEN"
            and operator is not None
            and not await _can_read_project_cases(db, operator, target_project_id)
        ):
            details = _redact_golden_gate_details(details)
        return _gate(
            4 if target_label == "QA" else 3,
            "LINEAGE_DEDUPE",
            "血缘定位与查重预警",
            issues,
            details=details,
        )

    exact = None
    if case.dedupe_hash:
        exact = (
            await db.execute(
                select(TestCase)
                .where(
                    TestCase.project_id == target_project_id,
                    TestCase.deleted_at.is_(None),
                    TestCase.dedupe_hash == case.dedupe_hash,
                )
                .order_by(TestCase.id)
                .limit(1)
            )
        ).scalar_one_or_none()
    if exact is not None:
        issues.append(f"{target_label} 空间已存在同 dedupe_hash 用例 {exact.code}，禁止重复导入")
        details["exact_duplicate"] = {"id": exact.id, "code": exact.code}
    else:
        code_case = (
            await db.execute(
                select(TestCase)
                .where(
                    TestCase.project_id == target_project_id,
                    TestCase.code == case.code,
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if code_case is not None:
            if code_case.deleted_at is not None:
                issues.append(
                    f"{target_label} 空间存在同编号已删除用例 {code_case.code}，请复制为新用例并修改编号后重新提交"
                )
            else:
                issues.append(
                    f"{target_label} 空间已存在同编号用例 {code_case.code}，请复制为新用例并修改编号后重新提交"
                )
            details["code_duplicate"] = {
                "id": code_case.id,
                "code": code_case.code,
                "deleted": code_case.deleted_at is not None,
            }

    candidates_stmt = select(TestCase).where(
        TestCase.project_id == target_project_id,
        TestCase.deleted_at.is_(None),
    )
    # 复用 core/search.py：先用标签关键词收窄疑似重复候选，再算相似度。
    keyword = ";".join(
        split_keywords(";".join(str(tag) for tag in (case.tags or [])))[:6]
    )
    similar_filter = keyword_condition(
        (TestCase.name, TestCase.query, TestCase.expected_answer), keyword
    )
    if similar_filter is not None:
        candidates_stmt = candidates_stmt.where(similar_filter)
    candidates = (
        await db.execute(
            candidates_stmt.order_by(TestCase.updated_at.desc()).limit(300)
        )
    ).scalars().all()
    source_text = _normalized_text(case)
    similar: list[dict[str, Any]] = []
    if source_text:
        for candidate in candidates:
            score = difflib.SequenceMatcher(
                None, source_text, _normalized_text(candidate)
            ).ratio()
            if score >= _SIMILAR_THRESHOLD:
                similar.append(
                    {
                        "id": candidate.id,
                        "code": candidate.code,
                        "name": candidate.name,
                        "score": round(score, 3),
                    }
                )
        similar.sort(key=lambda item: item["score"], reverse=True)
        similar = similar[:5]
    if similar:
        warnings.append(
            f"{target_label} 空间存在相似用例，评审时请确认是否应改为 UPDATE：" + "、".join(
                f"{item['code']}({item['score']})" for item in similar
            )
        )
        details["similar_cases"] = similar
    return _gate(4, "LINEAGE_DEDUPE", "血缘定位与查重预警", issues, details=details)



# ---------------------------------------------------------------------- #
# ARCH-001 §4.3：语义层 / 本地层字段分离 与 跨资产私有依赖门禁
# ---------------------------------------------------------------------- #
#: 本地层字段：流转合入时由目标阶段自行维护，不参与「零语义变更」判定
_LOCAL_ONLY_SNAPSHOT_FIELDS: frozenset[str] = frozenset(
    {
        "code",
        "environment_id",
        "simulator_template_id",
        "judge_template_id",
        "simulator_template_version",
        "judge_template_version",
        "status",
        "review_status",
        "owner",
        "dataset_version",
        "dedupe_hash",
        "snapshot_id",
    }
)
SEMANTIC_SNAPSHOT_FIELDS: tuple[str, ...] = tuple(
    field for field in SNAPSHOT_FIELDS if field not in _LOCAL_ONLY_SNAPSHOT_FIELDS
)


def _normalize_semantic(value: Any) -> Any:
    if isinstance(value, str):
        return " ".join(value.split())
    return value


def semantic_diff_snapshots(
    before: dict[str, Any], after: dict[str, Any]
) -> list[dict[str, Any]]:
    """仅比较业务语义字段，返回有实质变化的字段列表。

    除 ``SEMANTIC_SNAPSHOT_FIELDS`` 外，还纳入解析后的 Prompt ``simulator_template_code`` /
    ``judge_template_code``（模板 ID 属本地层，但模板编码变化属于业务语义变化）。
    """
    changed: list[dict[str, Any]] = []
    fields = [*SEMANTIC_SNAPSHOT_FIELDS, "simulator_template_code", "judge_template_code"]
    for field in fields:
        if field not in before and field not in after:
            continue
        old_value = _normalize_semantic(before.get(field))
        new_value = _normalize_semantic(after.get(field))
        if old_value != new_value:
            changed.append({"field": field, "before": before.get(field), "after": after.get(field)})
    return changed


def _redact_golden_gate_details(details: dict[str, Any]) -> dict[str, Any]:
    """对无 QA 读权的纯 DEV 调用方屏蔽黄金用例目标快照与字段级 Diff（仅保留变更布尔态）。"""
    diff = details.pop("diff", None)
    semantic = details.pop("semantic_diff", None)
    details.pop("target_snapshot", None)
    details["target_snapshot_redacted"] = True
    details["has_diff"] = bool(diff)
    details["has_semantic_diff"] = bool(semantic)
    return details


async def _gate_cross_asset_dependencies(
    db: AsyncSession, case: TestCase, source_project: Project, target_project: Project
) -> dict[str, Any]:
    """DEV → QA 门禁 5：用例引用的 Prompt / 口径 / 取数能力若仅存在于源 STAGE 私有空间则精准阻断。"""
    issues: list[str] = []
    details: dict[str, Any] = {}
    for field, label in (
        ("simulator_template_id", "模拟器模板"),
        ("judge_template_id", "裁判模板"),
    ):
        template_id = getattr(case, field, None)
        if template_id is None:
            continue
        template = await db.get(PromptTemplate, int(template_id))
        if template is None:
            continue
        visible_in_target = await resolve_l2_by_code(
            db,
            PromptTemplate,
            PromptTemplate.code,
            template.code,
            project_id=target_project.id,
            domain_id=target_project.domain_id,
        )
        if visible_in_target is None:
            diag = await diagnose_missing_l2_codes(
                db,
                PromptTemplate,
                PromptTemplate.code,
                {template.code},
                project_id=target_project.id,
                domain_id=target_project.domain_id,
                label=label,
                action_hint="Prompt 资产中心",
                sibling_hint=False,
            )
            scope_label = "阶段私有" if template.project_id is not None else "业务域共享"
            issues.append(
                diag.get(template.code)
                or f"{label} {template.code}（{scope_label}）在目标 QA 空间不可见，请先发布入业务域（publish-to-domain）后再流转"
            )
            details.setdefault("prompt_codes", []).append(template.code)

    plan = case.plan_spec if isinstance(case.plan_spec, dict) else {}
    required = plan.get("required_capabilities")
    if isinstance(required, list):
        for key in required:
            text = str(key or "").strip()
            if not text:
                continue
            capability = await resolve_l2_by_code(
                db,
                Capability,
                Capability.key,
                text,
                project_id=source_project.id,
                domain_id=source_project.domain_id,
            )
            if capability is None:
                continue
            visible_in_target = await resolve_l2_by_code(
                db,
                Capability,
                Capability.key,
                text,
                project_id=target_project.id,
                domain_id=target_project.domain_id,
            )
            if visible_in_target is None:
                diag = await diagnose_missing_l2_codes(
                    db,
                    Capability,
                    Capability.key,
                    {text},
                    project_id=target_project.id,
                    domain_id=target_project.domain_id,
                    label="取数能力",
                    action_hint="运维管理 → 取数能力",
                    sibling_hint=False,
                )
                issues.append(
                    diag.get(text)
                    or f"取数能力 {text} 仅存在于源阶段私有空间，请先发布入业务域后再流转"
                )
                details.setdefault("capability_keys", []).append(text)

    caliber_keys = _collect_caliber_keys(case)
    for key in caliber_keys:
        caliber = await resolve_l2_by_code(
            db,
            Caliber,
            Caliber.key,
            key,
            project_id=source_project.id,
            domain_id=source_project.domain_id,
        )
        if caliber is None:
            continue
        visible_in_target = await resolve_l2_by_code(
            db,
            Caliber,
            Caliber.key,
            key,
            project_id=target_project.id,
            domain_id=target_project.domain_id,
        )
        if visible_in_target is None:
            diag = await diagnose_missing_l2_codes(
                db,
                Caliber,
                Caliber.key,
                {key},
                project_id=target_project.id,
                domain_id=target_project.domain_id,
                label="业务口径",
                action_hint="业务口径管理",
                sibling_hint=False,
            )
            issues.append(
                diag.get(key)
                or f"业务口径 {key} 仅存在于源阶段私有空间，请先发布入业务域后再流转"
            )
            details.setdefault("caliber_keys", []).append(key)

    for raw_mid in case.judge_model_ids or []:
        try:
            mid = int(raw_mid)
        except (TypeError, ValueError):
            continue
        model = await db.get(ModelConfig, mid)
        if model is None:
            continue
        visible_in_target = await resolve_l2_by_code(
            db,
            ModelConfig,
            ModelConfig.code,
            model.code,
            project_id=target_project.id,
            domain_id=target_project.domain_id,
        )
        if visible_in_target is None:
            diag = await diagnose_missing_l2_codes(
                db,
                ModelConfig,
                ModelConfig.code,
                {model.code},
                project_id=target_project.id,
                domain_id=target_project.domain_id,
                label="裁判模型",
                action_hint="设置 → 模型配置",
                has_secret_fn=lambda item: bool(
                    getattr(item, "api_key_encrypted", None)
                    or getattr(item, "serve_password_encrypted", None)
                ),
                sibling_hint=False,
            )
            scope_label = "阶段私有" if model.project_id is not None else "业务域共享"
            issues.append(
                diag.get(model.code)
                or f"裁判模型 {model.code}（{scope_label}）在目标 QA 空间不可见，请先发布入业务域（publish-to-domain）后再流转"
            )
            details.setdefault("judge_model_codes", []).append(model.code)
    return _gate(
        5,
        "CROSS_ASSET_DEPENDENCIES",
        "跨资产私有依赖可见性",
        issues,
        details=details,
    )


def _collect_caliber_keys(case: TestCase) -> list[str]:
    """从答案契约 / 规则中递归收集引用的口径键（``caliber_key`` / ``source_ref``）。"""
    keys: list[str] = []

    def _walk(value: Any) -> None:
        if isinstance(value, dict):
            for attr in ("caliber_key", "source_ref"):
                raw = value.get(attr)
                if isinstance(raw, str):
                    text = raw.strip()
                    if text and text not in keys:
                        keys.append(text)
            for nested in value.values():
                _walk(nested)
        elif isinstance(value, (list, tuple)):
            for nested in value:
                _walk(nested)

    # B-08：RuleConfig 为 dict（extra=allow），必须递归遍历 dict/list 全部层级，
    # 覆盖 amounts / counts / dates 与 extra 扩展字段中的口径引用。
    _walk(case.answer_envelope if isinstance(case.answer_envelope, dict) else {})
    _walk(case.expected_rules)
    _walk(case.plan_spec if isinstance(case.plan_spec, dict) else {})
    return keys


async def _run_gates(
    db: AsyncSession,
    case: TestCase,
    target_project_id: int,
    *,
    target_domain_id: int | None = None,
    operator: CurrentUser | None = None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    evidence_gate, evidence = await _gate_execution_evidence(db, case)
    gates = [
        _gate_contract(case),
        await _gate_template_rules(
            db,
            case,
            case.project_id,
            target_project_id=target_project_id,
            target_domain_id=target_domain_id,
        ),
        evidence_gate,
    ]
    lineage_gate = await _gate_lineage_dedupe(
        db, case, target_project_id, source_project_id=case.project_id, operator=operator
    )
    gates.append(lineage_gate)
    source_project = await db.get(Project, case.project_id)
    target_project = await db.get(Project, target_project_id)
    if source_project is not None and target_project is not None:
        gates.append(
            await _gate_cross_asset_dependencies(db, case, source_project, target_project)
        )
    passed = all(gate["passed"] for gate in gates)
    details = lineage_gate["details"]
    warnings = [
        item
        for gate in gates
        for item in (gate.get("warnings") or [])
    ]
    warnings.extend(
        f"相似用例 {item['code']}（相似度 {item['score']}）"
        for item in details.get("similar_cases") or []
    )
    report = {
        "passed": passed,
        "direction": "DEV_TO_QA",
        "action_type": details.get("action_type", "CREATE"),
        "target_case_id": details.get("target_case_id"),
        "target_version_at_submit": details.get("target_version_at_submit"),
        "gates": gates,
        "warnings": warnings,
    }
    return report, evidence


async def _gate_transfer_asset_integrity(
    db: AsyncSession, case: TestCase, source_project: Project, target_project: Project
) -> dict[str, Any]:
    """QA_TO_DEV Gate 1：契约 + 域共享资产完整性。"""
    issues: list[str] = []
    warnings: list[str] = []
    details: dict[str, Any] = {}

    case_type = str(case.case_type or "SINGLE").strip().upper()
    if case_type not in {"SINGLE", "STATIC_MULTI", "DYNAMIC_MULTI"}:
        issues.append(f"不支持的用例类型: {case.case_type}")
    elif case_type == "SINGLE" and not (case.query or "").strip():
        issues.append("单轮用例必须填写 query")
    elif case_type in {"STATIC_MULTI", "DYNAMIC_MULTI"} and not (
        case.turns or case.user_goal
    ):
        issues.append("多轮用例必须填写 turns 或 user_goal")

    for field, label, expected in (
        ("simulator_template_id", "模拟器模板", "USER_SIMULATOR"),
        ("judge_template_id", "裁判模板", "LLM_JUDGE"),
    ):
        template_id = getattr(case, field, None)
        if template_id is None:
            continue
        template = await db.get(PromptTemplate, int(template_id))
        if template is None:
            issues.append(f"{label}不存在")
            continue
        if template.template_type != expected:
            issues.append(f"{label}类型不匹配（应为 {expected}）")
        if template.project_id not in (None, source_project.id):
            issues.append(f"{label}不属于当前空间")
        resolved = await resolve_l2_by_code(
            db,
            PromptTemplate,
            PromptTemplate.code,
            template.code,
            project_id=target_project.id,
            domain_id=target_project.domain_id,
        )
        if resolved is None:
            warnings.append(
                f"{label} {template.code} 在 DEV 空间暂无同编码模板，开发审批时需先准备"
            )
        details[label] = {"id": template.id, "code": template.code}

    plan = case.plan_spec if isinstance(case.plan_spec, dict) else {}
    required = plan.get("required_capabilities")
    if isinstance(required, list):
        for key in required:
            text = str(key or "").strip()
            if not text:
                continue
            capability = await resolve_l2_by_code(
                db,
                Capability,
                Capability.key,
                text,
                project_id=source_project.id,
                domain_id=source_project.domain_id,
            )
            if capability is None:
                issues.append(f"取数能力 {text} 在业务域共享资产中不存在")
            else:
                details.setdefault("capabilities", []).append(text)
    return _gate(
        1,
        "CONTRACT_AND_DOMAIN_ASSETS",
        "契约与域共享资产完整性",
        issues,
        warnings=warnings,
        details=details,
    )


async def _gate_transfer_target_alignment(
    db: AsyncSession, case: TestCase, target_project: Project
) -> dict[str, Any]:
    """QA_TO_DEV Gate 2：目标环境与模板对齐预检（只告警，不阻断）。"""
    warnings: list[str] = []
    details: dict[str, Any] = {}
    env_id = case.environment_id
    if env_id is not None:
        env = await db.get(Environment, int(env_id))
        if env is not None:
            target_env = (
                await db.execute(
                    select(Environment)
                    .where(
                        Environment.project_id == target_project.id,
                        Environment.code == env.code,
                        Environment.is_archived.is_(False),
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
            details["environment"] = {
                "source_code": env.code,
                "target_env_id": target_env.id if target_env else None,
            }
            if target_env is None:
                warnings.append(
                    f"DEV 空间缺少同名调测环境 {env.code}，审批合入时需人工确认"
                )
    for field, label in (
        ("simulator_template_id", "模拟器模板"),
        ("judge_template_id", "裁判模板"),
    ):
        template_id = getattr(case, field, None)
        if template_id is None:
            continue
        template = await db.get(PromptTemplate, int(template_id))
        if template is None:
            continue
        resolved = await resolve_l2_by_code(
            db,
            PromptTemplate,
            PromptTemplate.code,
            template.code,
            project_id=target_project.id,
            domain_id=target_project.domain_id,
        )
        details[label] = {
            "source_id": template.id,
            "source_code": template.code,
            "target_id": resolved.id if resolved else None,
        }
        if resolved is None:
            warnings.append(
                f"DEV 空间暂无同编码{label} {template.code}，审批时需关注"
            )
        elif template.project_id is not None and resolved.id != template.id:
            warnings.append(
                f"{label} {template.code} 将使用 DEV 同编码模板 {resolved.name}"
            )
    return _gate(
        2,
        "TARGET_ALIGNMENT",
        "目标环境与模板对齐预检",
        [],
        warnings=warnings,
        details=details,
    )


async def _run_transfer_gates(
    db: AsyncSession, case: TestCase, target_project: Project
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """QA_TO_DEV 三道前置体检（不要求 PASS，允许失败复现用例）。"""
    source_project = await db.get(Project, case.project_id)
    if source_project is None:
        raise NotFoundError("源 QA 项目不存在")
    gates = [
        await _gate_transfer_asset_integrity(db, case, source_project, target_project),
        await _gate_transfer_target_alignment(db, case, target_project),
        await _gate_lineage_dedupe(
            db,
            case,
            target_project.id,
            source_project_id=source_project.id,
            target_label="DEV",
        ),
    ]
    passed = all(gate["passed"] for gate in gates)
    lineage = gates[-1]["details"]
    warnings = [item for gate in gates for item in (gate.get("warnings") or [])]
    report = {
        "passed": passed,
        "direction": "QA_TO_DEV",
        "action_type": lineage.get("action_type", "CREATE"),
        "target_case_id": lineage.get("target_case_id"),
        "target_version_at_submit": lineage.get("target_version_at_submit"),
        "diff": lineage.get("diff") or [],
        "gates": gates,
        "warnings": warnings,
    }
    return report, None


# ---------------------------------------------------------------------- #
# 审计
# ---------------------------------------------------------------------- #
def _audit(
    db: AsyncSession,
    *,
    project_id: int,
    domain_id: int | None = None,
    user: CurrentUser | None,
    action: str,
    resource: str,
    resource_id: int | str,
    detail: dict[str, Any] | None = None,
) -> None:
    write_audit(
        db,
        project_id=project_id,
        domain_id=domain_id,
        user=user,
        action=action,
        resource=resource,
        resource_id=resource_id,
        detail=sanitize_audit_detail(detail),
    )


# ---------------------------------------------------------------------- #
# 链路 A：QA 全集 → Dev 子集
# ---------------------------------------------------------------------- #
async def _can_read_qa_cases(db: AsyncSession, operator: CurrentUser, qa: Project) -> bool:
    """操作者是否具备目标 QA 项目的用例读权（直属成员或域派生角色）。"""
    try:
        qa_perms, _ = await compute_project_permissions(db, operator, qa)
    except HTTPException:
        return False
    return "case:read" in qa_perms


async def _can_read_project_cases(db: AsyncSession, operator: CurrentUser, project_id: int) -> bool:
    """操作者是否具备指定项目的用例读权（黄金集盲测过滤的统一判定）。"""
    project = await db.get(Project, int(project_id))
    if project is None:
        return False
    return await _can_read_qa_cases(db, operator, project)


async def _assert_can_read_upstream_case(
    db: AsyncSession, operator: CurrentUser, qa_case: TestCase
) -> None:
    """上游 / 目标用例为 QA_GOLDEN 且操作者无该项目读权时拒绝（防黄金集盲猜与 Diff 泄露）。"""
    if qa_case.case_tier != "QA_GOLDEN":
        return
    if not await _can_read_project_cases(db, operator, int(qa_case.project_id)):
        raise ForbiddenError("黄金用例内容仅对具备 QA 用例读权的成员开放")


async def list_upstream_qa_cases(
    dev_project_id: int,
    *,
    operator: CurrentUser,
    tag: str | None = None,
    caliber: str | None = None,
    module: str | None = None,
    keyword: str | None = None,
    page: int = 1,
    page_size: int = 20,
) -> UpstreamCaseList:
    page = max(1, int(page))
    page_size = min(max(1, int(page_size)), 200)
    async with open_bypass_session() as db:
        dev, qa = await _load_dev_scope(db, dev_project_id)
        await _require_project_permission(db, operator, dev.id, CASE_FLOW_PULL)
        # 同域拉取权限（Dev 侧 case_flow:pull）即允许只读同域 QA 基线；
        # 不强制要求 Dev 成员同时是 QA 项目成员。

        conditions: list[Any] = [
            TestCase.project_id == qa.id,
            TestCase.deleted_at.is_(None),
        ]
        # ARCH-001 §4.3 防线 5：不具备目标 QA 读权的纯 DEV 成员硬过滤 QA_GOLDEN（防 caliber= 关键词盲猜答案）
        if not await _can_read_qa_cases(db, operator, qa):
            conditions.append(TestCase.case_tier != "QA_GOLDEN")
        tag_filter = json_array_keyword_condition(TestCase.tags, tag)
        if tag_filter is not None:
            conditions.append(tag_filter)
        module_filter = json_array_keyword_condition(TestCase.tags, module)
        if module_filter is not None:
            conditions.append(module_filter)
        if keyword:
            clause = keyword_condition(
                (TestCase.code, TestCase.name, TestCase.description), keyword
            )
            if clause is not None:
                conditions.append(clause)
        if caliber:
            clause = keyword_condition((TestCase.expected_answer,), caliber)
            if clause is not None:
                conditions.append(clause)

        total = int(
            (
                await db.execute(
                    select(func.count()).select_from(TestCase).where(*conditions)
                )
            ).scalar_one()
        )
        rows = (
            await db.execute(
                select(TestCase)
                .where(*conditions)
                .order_by(TestCase.updated_at.desc(), TestCase.id.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        ).scalars().all()

        lineage_keys = [row.lineage_key for row in rows if row.lineage_key]
        paired_map: dict[str, TestCase] = {}
        if lineage_keys:
            paired_rows = (
                await db.execute(
                    select(TestCase).where(
                        TestCase.project_id == dev.id,
                        TestCase.lineage_key.in_(lineage_keys),
                        TestCase.deleted_at.is_(None),
                    )
                )
            ).scalars().all()
            paired_map = {row.lineage_key: row for row in paired_rows}

        items = []
        for row in rows:
            paired = paired_map.get(row.lineage_key) if row.lineage_key else None
            items.append(
                UpstreamCaseItem(
                    id=row.id,
                    code=row.code,
                    name=row.name,
                    description=row.description,
                    case_type=row.case_type,
                    priority=row.priority,
                    tags=row.tags,
                    case_tier=row.case_tier or "QA_BASELINE",
                    current_version=row.current_version,
                    updated_at=row.updated_at,
                    dedupe_hash=row.dedupe_hash,
                    paired_dev_case_id=paired.id if paired else None,
                    paired_dev_case_code=paired.code if paired else None,
                )
            )
        return UpstreamCaseList(
            items=items,
            total=total,
            page=page,
            page_size=page_size,
            project_id=qa.id,
            project_code=qa.code,
        )


async def pull_subset_from_qa(
    dev_project_id: int,
    qa_case_ids: list[int],
    *,
    operator: CurrentUser,
    conflict_policy: str = "skip",
) -> PullResult:
    if conflict_policy not in {"skip", "overwrite", "new_lineage"}:
        raise ValidationError("conflict_policy 仅支持 skip / overwrite / new_lineage")
    ordered = list(dict.fromkeys(int(cid) for cid in qa_case_ids))
    result = PullResult()
    async with open_bypass_session() as db:
        dev, qa = await _load_dev_scope(db, dev_project_id)
        await _require_project_permission(db, operator, dev.id, CASE_FLOW_PULL)
        # 同域拉取权限（Dev 侧 case_flow:pull）即允许只读同域 QA 基线；
        # 不强制要求 Dev 成员同时是 QA 项目成员。
        for qa_case_id in ordered:
            qa_case = await db.get(TestCase, qa_case_id)
            if (
                qa_case is None
                or qa_case.project_id != qa.id
                or qa_case.deleted_at is not None
            ):
                result.failed += 1
                result.items.append(
                    PullItemResult(
                        qa_case_id=qa_case_id,
                        status="failed",
                        message="QA 用例不存在或已删除",
                    )
                )
                continue
            snapshot = await _latest_snapshot(db, qa_case)
            remapped = await _remap_references(db, snapshot, dev.id)
            lineage = _ensure_lineage(qa_case)
            paired = (
                await db.execute(
                    select(TestCase)
                    .where(
                        TestCase.project_id == dev.id,
                        TestCase.lineage_key == lineage,
                        TestCase.deleted_at.is_(None),
                    )
                    .order_by(TestCase.id)
                    .limit(1)
                )
            ).scalar_one_or_none()

            if paired is not None and conflict_policy == "skip":
                result.skipped += 1
                result.items.append(
                    PullItemResult(
                        qa_case_id=qa_case_id,
                        status="skipped",
                        dev_case_id=paired.id,
                        dev_case_code=paired.code,
                        message="Dev 已存在血缘配对，按 skip 策略跳过",
                    )
                )
                continue

            if paired is not None and conflict_policy == "overwrite":
                _apply_snapshot(paired, remapped, include_code=False)
                paired.origin_type = "PULLED_FROM_QA"
                paired.case_tier = "DEV_WORKING"
                paired.upstream_case_id = qa_case.id
                paired.upstream_revision_version = qa_case.current_version
                paired.updated_by = operator.username
                # B-02：跨阶段 UPDATE 合并复制 HIGH 风险时同步归一化为 PENDING，
                # 避免 preserve_local 保留 NOT_REQUIRED 制造 HIGH + NOT_REQUIRED。
                high_review_required = (
                    str(paired.risk_level or "").upper() == "HIGH"
                    and str(paired.review_status or "").upper() == "NOT_REQUIRED"
                )
                if high_review_required:
                    paired.review_status = "PENDING"
                    paired.reviewed_by = None
                    paired.dataset_version = None
                paired.current_version += 1
                await db.flush()
                summary = f"从 QA 用例 {qa_case.code} 同步最新快照"
                if high_review_required:
                    summary += "；风险等级 HIGH，评审状态自动置为待评审"
                db.add(
                    TestCaseRevision(
                        case_id=paired.id,
                        project_id=dev.id,
                        version=paired.current_version,
                        change_type="UPDATE",
                        operator=operator.username,
                        summary=summary,
                        snapshot=build_snapshot(paired),
                    )
                )
                result.updated += 1
                result.items.append(
                    PullItemResult(
                        qa_case_id=qa_case_id,
                        status="updated",
                        dev_case_id=paired.id,
                        dev_case_code=paired.code,
                        message="已覆盖 Dev 血缘配对用例",
                    )
                )
                continue

            desired_code = snapshot.get("code") or qa_case.code
            code = await _unique_case_code(db, dev.id, str(desired_code))
            case_fields = {
                key: value
                for key, value in remapped.items()
                if key in TestCase.__table__.columns and key not in {"id", "project_id", "code"}
            }
            case = TestCase(
                **case_fields,
                project_id=dev.id,
                code=code,
                current_version=1,
                created_by=operator.username,
                updated_by=operator.username,
                lineage_key=(
                    uuid.uuid4().hex if conflict_policy == "new_lineage" else lineage
                ),
                upstream_case_id=qa_case.id,
                upstream_revision_version=qa_case.current_version,
                origin_type="PULLED_FROM_QA",
                case_tier="DEV_WORKING",
            )
            db.add(case)
            await db.flush()
            db.add(
                TestCaseRevision(
                    case_id=case.id,
                    project_id=dev.id,
                    version=1,
                    change_type="CREATE",
                    operator=operator.username,
                    summary=f"从 QA 用例 {qa_case.code} 拉取",
                    snapshot=build_snapshot(case),
                )
            )
            result.created += 1
            result.items.append(
                PullItemResult(
                    qa_case_id=qa_case_id,
                    status="created",
                    dev_case_id=case.id,
                    dev_case_code=case.code,
                    message="已复制为新的 Dev 用例",
                )
            )
        await db.commit()
    return result


async def check_upstream_updates(
    dev_project_id: int, *, operator: CurrentUser
) -> list[UpstreamUpdateItem]:
    async with open_bypass_session() as db:
        dev, qa = await _load_dev_scope(db, dev_project_id)
        await _require_project_permission(db, operator, dev.id, CASE_FLOW_PULL)
        rows = (
            await db.execute(
                select(TestCase).where(
                    TestCase.project_id == dev.id,
                    TestCase.upstream_case_id.is_not(None),
                    TestCase.deleted_at.is_(None),
                )
            )
        ).scalars().all()
        if not rows:
            return []
        upstream_ids = {int(row.upstream_case_id) for row in rows if row.upstream_case_id}
        upstream_rows = (
            await db.execute(
                select(TestCase).where(
                    TestCase.project_id == qa.id,
                    TestCase.id.in_(upstream_ids),
                    TestCase.deleted_at.is_(None),
                )
            )
        ).scalars().all()
        upstream_map = {row.id: row for row in upstream_rows}
        # P0-06 黄金集盲测：无 QA case:read 权限的纯 DEV 调用方严格过滤 QA_GOLDEN 上游
        can_read_qa = await _can_read_qa_cases(db, operator, qa)
        updates: list[UpstreamUpdateItem] = []
        for row in rows:
            upstream = upstream_map.get(int(row.upstream_case_id or 0))
            if upstream is None:
                continue
            if upstream.case_tier == "QA_GOLDEN" and not can_read_qa:
                continue
            local_version = int(row.upstream_revision_version or 0)
            if upstream.current_version <= local_version:
                continue
            updates.append(
                UpstreamUpdateItem(
                    dev_case_id=row.id,
                    dev_case_code=row.code,
                    dev_case_name=row.name,
                    upstream_case_id=upstream.id,
                    upstream_case_code=upstream.code,
                    local_version=local_version,
                    upstream_version=upstream.current_version,
                    upstream_updated_at=upstream.updated_at,
                )
            )
        return updates


async def get_upstream_diff(
    dev_case_id: int, *, operator: CurrentUser
) -> UpstreamDiff:
    async with open_bypass_session() as db:
        dev_case = await db.get(TestCase, dev_case_id)
        if dev_case is None or dev_case.deleted_at is not None:
            raise NotFoundError("Dev 用例不存在")
        dev = await db.get(Project, dev_case.project_id)
        if dev is None or dev.stage != "DEV":
            raise ValidationError("仅 DEV 用例支持上游 Diff")
        await _require_project_permission(db, operator, dev.id, CASE_FLOW_PULL)
        if dev_case.upstream_case_id is None:
            raise ValidationError("该用例尚未绑定 QA 上游")
        qa_case = await db.get(TestCase, dev_case.upstream_case_id)
        if qa_case is None or qa_case.deleted_at is not None:
            raise NotFoundError("上游 QA 用例不存在")
        await _require_domain_pair(db, dev.id, qa_case.project_id)
        await _assert_can_read_upstream_case(db, operator, qa_case)
        local_snapshot = await _latest_snapshot(db, dev_case)
        upstream_snapshot = await _latest_snapshot(db, qa_case)
        changes = [
            item
            for item in diff_snapshots(local_snapshot, upstream_snapshot)
            if str(item.get("path") or "").split(".", 1)[0].split("[", 1)[0]
            not in STAGE_LOCAL_FIELDS
        ]
        return UpstreamDiff(
            dev_case_id=dev_case.id,
            dev_case_code=dev_case.code,
            upstream_case_id=qa_case.id,
            local_version=int(dev_case.upstream_revision_version or 0),
            upstream_version=qa_case.current_version,
            changes=changes,
            total=len(changes),
        )


async def sync_from_upstream(
    dev_case_id: int, *, operator: CurrentUser
) -> dict[str, Any]:
    async with open_bypass_session() as db:
        dev_case = await db.get(TestCase, dev_case_id)
        if dev_case is None or dev_case.deleted_at is not None:
            raise NotFoundError("Dev 用例不存在")
        dev = await db.get(Project, dev_case.project_id)
        if dev is None or dev.stage != "DEV":
            raise ValidationError("仅 DEV 用例支持上游同步")
        await _require_project_permission(db, operator, dev.id, CASE_FLOW_PULL)
        if dev_case.upstream_case_id is None:
            raise ValidationError("该用例尚未绑定 QA 上游")
        qa_case = await db.get(TestCase, dev_case.upstream_case_id)
        if qa_case is None or qa_case.deleted_at is not None:
            raise NotFoundError("上游 QA 用例不存在")
        await _require_domain_pair(db, dev.id, qa_case.project_id)
        await _assert_can_read_upstream_case(db, operator, qa_case)
        local_snapshot = await _latest_snapshot(db, dev_case)
        upstream_snapshot = await _latest_snapshot(db, qa_case)
        changes = diff_snapshots(local_snapshot, upstream_snapshot)
        remapped = await _remap_references(db, upstream_snapshot, dev.id)
        _apply_snapshot(dev_case, remapped, include_code=False)
        dev_case.origin_type = "PULLED_FROM_QA"
        dev_case.case_tier = "DEV_WORKING"
        dev_case.upstream_revision_version = qa_case.current_version
        dev_case.updated_by = operator.username
        # B-02：与 pull 覆盖分支同口径，复制 HIGH 风险时必须归一化为待评审。
        high_review_required = (
            str(dev_case.risk_level or "").upper() == "HIGH"
            and str(dev_case.review_status or "").upper() == "NOT_REQUIRED"
        )
        if high_review_required:
            dev_case.review_status = "PENDING"
            dev_case.reviewed_by = None
            dev_case.dataset_version = None
        dev_case.current_version += 1
        await db.flush()
        summary = f"同步 QA 用例 {qa_case.code} v{qa_case.current_version}"
        if high_review_required:
            summary += "；风险等级 HIGH，评审状态自动置为待评审"
        db.add(
            TestCaseRevision(
                case_id=dev_case.id,
                project_id=dev.id,
                version=dev_case.current_version,
                change_type="UPDATE",
                operator=operator.username,
                summary=summary,
                snapshot=build_snapshot(dev_case),
            )
        )
        await db.commit()
        return {
            "dev_case_id": dev_case.id,
            "dev_case_code": dev_case.code,
            "version": dev_case.current_version,
            "upstream_revision_version": dev_case.upstream_revision_version,
            "changes": changes,
        }


async def ignore_upstream_version(
    dev_case_id: int, *, operator: CurrentUser, reason: str | None = None
) -> dict[str, Any]:
    async with open_bypass_session() as db:
        dev_case = await db.get(TestCase, dev_case_id)
        if dev_case is None or dev_case.deleted_at is not None:
            raise NotFoundError("Dev 用例不存在")
        dev = await db.get(Project, dev_case.project_id)
        if dev is None or dev.stage != "DEV":
            raise ValidationError("仅 DEV 用例支持忽略上游版本")
        # R1-D09：忽略上游会持久化本地基线版本（写操作），必须具备用例写权限，
        # 不再仅凭只读拉取权限 case_flow:pull 放行。
        await _require_project_permission(db, operator, dev.id, "case:update")
        if dev_case.upstream_case_id is None:
            raise ValidationError("该用例尚未绑定 QA 上游")
        qa_case = await db.get(TestCase, dev_case.upstream_case_id)
        if qa_case is None or qa_case.deleted_at is not None:
            raise NotFoundError("上游 QA 用例不存在")
        await _require_domain_pair(db, dev.id, qa_case.project_id)
        await _assert_can_read_upstream_case(db, operator, qa_case)
        clean_reason = (reason or "").strip() or None
        dev_case.upstream_revision_version = qa_case.current_version
        dev_case.updated_by = operator.username
        _audit(
            db,
            project_id=dev.id,
            domain_id=dev.domain_id,
            user=operator,
            action="case_upstream:ignored",
            resource="test_case",
            resource_id=dev_case.id,
            detail={
                "dev_case_id": dev_case.id,
                "dev_case_code": dev_case.code,
                "upstream_case_id": qa_case.id,
                "upstream_case_code": qa_case.code,
                "ignored_version": qa_case.current_version,
                "reason": clean_reason,
            },
        )
        await db.commit()
        return {
            "dev_case_id": dev_case.id,
            "ignored_upstream_version": qa_case.current_version,
        }


# ---------------------------------------------------------------------- #
# 链路 B：Dev → QA 四道门禁晋级
# ---------------------------------------------------------------------- #
async def submit_promotion(
    source_project_id: int,
    source_case_ids: list[int],
    *,
    operator: CurrentUser,
    note: str | None = None,
    attached_trace_uid: str | None = None,
) -> list[PromotionOut]:
    ordered = list(dict.fromkeys(int(cid) for cid in source_case_ids))
    if not ordered:
        raise ValidationError("至少选择一条用例")
    created: list[ApprovalRequest] = []
    async with open_bypass_session() as db:
        source, target, direction = await _load_transfer_pair(db, source_project_id)
        await _require_project_permission(
            db, operator, source.id, CASE_FLOW_PROMOTE_SUBMIT
        )
        await _validate_attached_trace(db, attached_trace_uid, source.id)
        pending_case_ids = set(
            (
                await db.execute(
                    select(ApprovalRequest.resource_id).where(
                        ApprovalRequest.kind.in_(_CASE_FLOW_KINDS),
                        ApprovalRequest.resource_type == "test_case",
                        ApprovalRequest.source_project_id == source.id,
                        ApprovalRequest.target_project_id == target.id,
                        ApprovalRequest.status == "PENDING",
                        ApprovalRequest.resource_id.in_(ordered),
                    )
                )
            ).scalars().all()
        )
        if pending_case_ids:
            raise ConflictError(
                "以下用例已有待审批流转单，请等待审批或先撤回："
                + "、".join(str(item) for item in sorted(pending_case_ids))
            )
        for case_id in ordered:
            case = await db.get(TestCase, case_id)
            if (
                case is None
                or case.project_id != source.id
                or case.deleted_at is not None
            ):
                raise NotFoundError(f"用例 {case_id} 不存在或不属于当前项目")
            case_status = str(case.status or "").upper()
            if direction == "DEV_TO_QA" and case_status != "ACTIVE":
                raise ValidationError(
                    f"用例 {case.code} 当前状态为 {case.status}，仅支持 ACTIVE 状态的用例申请晋级"
                )
            if direction == "QA_TO_DEV" and case_status == "DISABLED":
                raise ValidationError(
                    f"用例 {case.code} 已停用（DISABLED），不可下发给开发"
                )
            lineage = _ensure_lineage(case)
            # ARCH-001 §4.3 防线 3：同血缘双向单在途锁（不分方向）
            in_flight = (
                await db.execute(
                    select(ApprovalRequest.id).where(
                        ApprovalRequest.kind.in_(_CASE_FLOW_KINDS),
                        ApprovalRequest.source_domain_id == source.domain_id,
                        _flow_lineage_expr() == lineage,
                        ApprovalRequest.status == "PENDING",
                    )
                )
            ).scalars().all()
            if in_flight:
                raise ConflictError(
                    "该血缘已有在途流转单（DEV→QA 或 QA→DEV），同血缘同一时刻仅允许 1 张在途单："
                    + "、".join(str(item) for item in in_flight)
                )
            snapshot = await _latest_snapshot(db, case)
            if direction == "DEV_TO_QA":
                report, evidence = await _run_gates(
                    db, case, target.id, target_domain_id=target.domain_id, operator=operator
                )
            else:
                report, evidence = await _run_transfer_gates(db, case, target)
            promotion = _new_flow_approval(
                source=source,
                target=target,
                direction=direction,
                source_case_id=case.id,
                source_candidate_id=None,
                lineage=lineage,
                attached_trace_uid=attached_trace_uid,
                source_revision_version=case.current_version,
                source_snapshot=snapshot,
                target_case_id=report.get("target_case_id"),
                action_type=report["action_type"],
                passed=bool(report["passed"]),
                gate_report=report,
                evidence_snapshot=evidence,
                submit_note=note,
                submitted_by=operator.username,
                requested_by_id=operator.id,
                title=(
                    f"用例晋级申请 · {case.code}"
                    if direction == "DEV_TO_QA"
                    else f"用例下发申请 · {case.code}"
                ),
                summary=note or f"{operator.username} 提交用例 {case.code} 流转申请",
            )
            db.add(promotion)
            try:
                await db.flush()
            except IntegrityError as exc:
                # uq_case_promotion_domain_lineage_pending 兜底并发双向提单
                raise ConflictError(
                    "该血缘已有在途流转单，请等待审批或先撤回"
                ) from exc
            created.append(promotion)
            if report["passed"]:
                _audit(
                    db,
                    project_id=target.id,
                    domain_id=source.domain_id,
                    user=operator,
                    action=(
                        "case_promotion:submitted"
                        if direction == "DEV_TO_QA"
                        else "case_transfer:submitted"
                    ),
                    resource="case_promotion",
                    resource_id=promotion.id,
                    detail={
                        "direction": direction,
                        "source_project_id": source.id,
                        "source_case_id": case.id,
                        "source_case_code": case.code,
                        "action_type": report["action_type"],
                        "gate_report": report,
                    },
                )
        await db.commit()
        # ARCH-009：审批提交通知统一由 ApprovalService._notify_submitted 发射，
        # 不再保留旧 case_promotion.* / case_transfer.* 双轨事件。
        return [PromotionOut.model_validate(item) for item in created]


async def submit_transfer_to_dev(
    qa_project_id: int,
    source_case_ids: list[int],
    *,
    operator: CurrentUser,
    note: str | None = None,
    attached_trace_uid: str | None = None,
) -> list[PromotionOut]:
    """QA → DEV 测试主动下发（走三道体检 + 开发审批）。"""
    return await submit_promotion(
        qa_project_id,
        source_case_ids,
        operator=operator,
        note=note,
        attached_trace_uid=attached_trace_uid,
    )


_VALID_CASE_TYPES: frozenset[str] = frozenset(
    {"SINGLE", "STATIC_MULTI", "DYNAMIC_MULTI"}
)


def _validate_case_draft(
    draft: dict[str, Any] | None,
    *,
    raw_question: str,
) -> dict[str, Any] | None:
    """B-06：候选 draft 创建/更新时按 CaseCreate 归一校验并仅保留合法白名单字段。"""
    if draft is None:
        return None
    if not isinstance(draft, dict):
        raise ValidationError("候选草稿必须是对象")
    if not draft:
        return {}
    from agent_eval.schemas.case import CaseCreate

    raw_case_type = draft.get("case_type")
    case_type = str(raw_case_type or "SINGLE").strip().upper()
    if case_type not in _VALID_CASE_TYPES:
        raise ValidationError(f"不支持的用例类型: {raw_case_type}")
    allowed = set(CaseCreate.model_fields)
    cleaned: dict[str, Any] = {
        key: value for key, value in draft.items() if key in allowed
    }
    cleaned["case_type"] = case_type
    cleaned.setdefault("code", "CANDIDATE-DRAFT")
    cleaned.setdefault(
        "name", str(draft.get("name") or raw_question or "候选坏例")[:200]
    )
    if case_type == "SINGLE" and not cleaned.get("query"):
        cleaned["query"] = raw_question
    try:
        validated = CaseCreate.model_validate(cleaned)
    except PydanticValidationError as exc:
        first = exc.errors()[0]
        raise ValidationError(
            f"候选草稿字段校验失败: {first.get('msg') or exc}"
        ) from exc
    normalized = validated.model_dump()
    result = {key: normalized.get(key) for key in draft if key in allowed}
    if (
        normalized.get("review_status") == "PENDING"
        and str(normalized.get("risk_level") or "").upper() == "HIGH"
    ):
        result["review_status"] = "PENDING"
        result["dataset_version"] = None
        result["reviewed_by"] = None
    return result


def normalize_candidate_draft(
    draft: dict[str, Any] | None, *, raw_question: str
) -> dict[str, Any] | None:
    """公开给候选 API 使用的草稿校验入口。"""
    return _validate_case_draft(draft, raw_question=raw_question)


def _normalize_case_snapshot(
    snapshot: dict[str, Any],
    *,
    default_code: str | None = None,
    default_name: str | None = None,
    default_query: str | None = None,
) -> dict[str, Any]:
    """B-06：对跨阶段流转快照 / 候选探针执行与 CaseCreate 一致的归一校验。"""
    if not isinstance(snapshot, dict):
        raise ValidationError("用例快照必须是对象")
    from typing import Any as TypingAny
    from typing import get_args

    from agent_eval.schemas.case import CaseCreate

    raw = dict(snapshot)
    raw_case_type = raw.get("case_type")
    case_type = str(raw_case_type or "SINGLE").strip().upper()
    if case_type not in _VALID_CASE_TYPES:
        raise ValidationError(f"不支持的用例类型: {raw_case_type}")
    allowed = set(CaseCreate.model_fields)
    cleaned: dict[str, Any] = {}
    for key, value in raw.items():
        if key not in allowed:
            continue
        field = CaseCreate.model_fields[key]
        nullable = (
            field.annotation is TypingAny
            or type(None) in get_args(field.annotation)
        )
        if value is None and not nullable:
            # 历史快照可能把非空字段存成 JSON null（如 request_variables / judge_model_ids），
            # 交由 CaseCreate 默认值归一，而不是误报类型错误。
            continue
        cleaned[key] = value
    cleaned["case_type"] = case_type
    cleaned.setdefault(
        "code", default_code or f"CANDIDATE-{uuid.uuid4().hex[:8]}"
    )
    cleaned.setdefault(
        "name",
        str(raw.get("name") or default_name or raw.get("query") or "候选坏例")[:200],
    )
    if case_type == "SINGLE" and not cleaned.get("query"):
        if default_query is None and not raw.get("query"):
            raise ValidationError("单轮用例必须填写 query")
        cleaned["query"] = default_query or raw.get("query")
    try:
        validated = CaseCreate.model_validate(cleaned)
    except PydanticValidationError as exc:
        first = exc.errors()[0]
        raise ValidationError(
            f"用例快照字段校验失败: {first.get('msg') or exc}"
        ) from exc
    return validated.model_dump()


def _probe_case_from_snapshot(snapshot: dict[str, Any], project_id: int) -> TestCase:
    normalized = _normalize_case_snapshot(snapshot)
    fields = {
        key: value
        for key, value in normalized.items()
        if key in TestCase.__table__.columns
    }
    probe = TestCase(**fields, project_id=project_id, current_version=0)
    probe.lineage_key = str(snapshot.get("lineage_key") or uuid.uuid4().hex)
    return probe


async def transfer_candidate_to_dev(
    candidate_id: int,
    *,
    operator: CurrentUser,
    note: str | None = None,
    attached_trace_uid: str | None = None,
) -> PromotionOut:
    """QA 候选坏例一键转交 DEV 审批。"""
    async with open_bypass_session() as db:
        candidate = (
            await db.execute(
                select(CaseCandidate)
                .where(CaseCandidate.id == candidate_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if candidate is None:
            raise NotFoundError("候选用例不存在")
        # R1-A16 / SR-16：已转正 / 已拒绝候选不可再次转交，避免状态被覆盖及后续不一致。
        if candidate.status == "PROMOTED" or candidate.promoted_case_id is not None:
            raise ConflictError("候选坏例已转正为正式用例，不能再次转交开发")
        if candidate.status == "REJECTED":
            raise ConflictError("候选坏例已被拒绝，不能转交开发")
        source = await db.get(Project, candidate.project_id)
        if source is None or source.stage != "QA":
            raise ValidationError("仅 QA 候选池可以转交开发")
        await _require_project_permission(
            db, operator, source.id, CASE_FLOW_PROMOTE_SUBMIT
        )
        target = await _dev_project_for(db, source.domain_id)
        await _require_domain_pair(db, source.id, target.id)
        resolved_trace_uid = attached_trace_uid or candidate.trace_uid
        if attached_trace_uid:
            # 用户显式指定时必须严格校验，避免填错 UID 直到审批才报错。
            await _validate_attached_trace(db, attached_trace_uid, source.id)
        elif resolved_trace_uid:
            # 历史候选的 trace 可能已被 TTL 清理：优雅跳过，不阻断转交。
            try:
                await _validate_attached_trace(db, resolved_trace_uid, source.id)
            except ValidationError:
                resolved_trace_uid = None

        pending = await candidate_inflight_approval_id(db, int(candidate.id))
        if pending is not None:
            raise ConflictError("该候选已转交开发审批中，请等待审批或先撤回")

        source_case: TestCase | None = None
        if candidate.promoted_case_id is not None:
            source_case = await db.get(TestCase, candidate.promoted_case_id)
        if source_case is not None and source_case.deleted_at is None:
            snapshot = await _latest_snapshot(db, source_case)
            probe = source_case
            source_revision_version = source_case.current_version
        else:
            draft = candidate.draft if isinstance(candidate.draft, dict) else {}
            snapshot = dict(draft)
            snapshot.setdefault("query", candidate.raw_question)
            snapshot.setdefault("code", f"CANDIDATE-{candidate.id}")
            snapshot.setdefault("name", candidate.raw_question[:80])
            snapshot.setdefault("case_type", "SINGLE")
            probe = _probe_case_from_snapshot(snapshot, source.id)
            source_revision_version = 0

        report, _ = await _run_transfer_gates(db, probe, target)
        # 血缘键：优先沿用已转正 QA 用例的血缘，否则为候选探针建立新血缘
        lineage = _ensure_lineage(source_case) if source_case is not None else _ensure_lineage(probe)
        # ARCH-001 §4.3 防线 3：同血缘双向单在途锁（不分方向）
        in_flight = (
            await db.execute(
                select(ApprovalRequest.id).where(
                    ApprovalRequest.kind.in_(_CASE_FLOW_KINDS),
                    ApprovalRequest.source_domain_id == source.domain_id,
                    _flow_lineage_expr() == lineage,
                    ApprovalRequest.status == "PENDING",
                )
            )
        ).scalars().all()
        if in_flight:
            raise ConflictError(
                "该血缘已有在途流转单（DEV→QA 或 QA→DEV），同血缘同一时刻仅允许 1 张在途单："
                + "、".join(str(item) for item in in_flight)
            )
        promotion = _new_flow_approval(
            source=source,
            target=target,
            direction="QA_TO_DEV",
            source_case_id=source_case.id if source_case is not None else None,
            source_candidate_id=candidate.id,
            lineage=lineage,
            attached_trace_uid=resolved_trace_uid,
            source_revision_version=source_revision_version,
            source_snapshot=snapshot,
            target_case_id=report.get("target_case_id"),
            action_type=report["action_type"],
            passed=bool(report["passed"]),
            gate_report=report,
            evidence_snapshot=None,
            submit_note=note,
            submitted_by=operator.username,
            requested_by_id=operator.id,
            title=f"坏例转交开发 · 候选 #{candidate.id}",
            summary=note or f"{operator.username} 将候选 #{candidate.id} 转交开发分析",
        )
        db.add(promotion)
        if report["passed"]:
            candidate.status = "TRIAGED"
        try:
            await db.flush()
        except IntegrityError as exc:
            raise ConflictError("该候选已有待审批转交单") from exc
        if report["passed"]:
            _audit(
                db,
                project_id=target.id,
                domain_id=source.domain_id,
                user=operator,
                action="case_transfer:candidate_submitted",
                resource="case_promotion",
                resource_id=promotion.id,
                detail={
                    "direction": "QA_TO_DEV",
                    "source_candidate_id": candidate.id,
                    "source_case_id": source_case.id if source_case is not None else None,
                    "attached_trace_uid": promotion.attached_trace_uid,
                    "gate_report": report,
                },
            )
        await db.commit()
        # ARCH-009：统一走 ApprovalService 的 approval.case_flow_submitted。
        return PromotionOut.model_validate(promotion)


def _forbid_self_review(
    promotion: ApprovalRequest, reviewer: CurrentUser, *, break_glass: bool = False
) -> None:
    """同一用户不得审批自己发起的流转单；仅超管显式 break_glass 放行。"""
    if (
        promotion.submitted_by == reviewer.username
        and not (break_glass and is_platform_admin(reviewer))
    ):
        raise ForbiddenError(
            "禁止审批自己发起的流转单", code="SELF_APPROVAL_FORBIDDEN"
        )


async def _validate_attached_trace(
    db: AsyncSession, trace_uid: str | None, project_id: int
) -> None:
    """提单时校验附带 Trace 确实属于源项目，避免审批人点开才发现 UID 填错。"""
    if not trace_uid:
        return
    exists = await db.scalar(
        select(ExecutionRecord.id)
        .where(
            ExecutionRecord.trace_uid == trace_uid,
            ExecutionRecord.project_id == project_id,
        )
        .limit(1)
    )
    if exists is None:
        raise ValidationError("附带的 trace_uid 不属于当前源项目")


async def _load_promotion_for_update(
    db: AsyncSession, promotion_id: int
) -> ApprovalRequest:
    # NEW-01：锁审批行前先按关联候选预锁候选行，与 PATCH /candidates/{id}、
    # resubmit 保持严格一致的 候选行 → 审批行 锁序，避免反向死锁。
    pre_row = (
        await db.execute(
            select(
                ApprovalRequest.id,
                ApprovalRequest.kind,
                ApprovalRequest.resource_type,
                ApprovalRequest.resource_id,
                ApprovalRequest.detail_json,
            ).where(
                ApprovalRequest.id == promotion_id,
                ApprovalRequest.kind.in_(_CASE_FLOW_KINDS),
            )
        )
    ).first()
    if pre_row is not None:
        detail = pre_row[4] if isinstance(pre_row[4], dict) else {}
        candidate_value = detail.get("source_candidate_id")
        if candidate_value is None and str(pre_row[2] or "") == "case_candidate":
            candidate_value = pre_row[3]
        if candidate_value is not None:
            try:
                candidate_id = int(candidate_value)
            except (TypeError, ValueError):
                candidate_id = None
            if candidate_id is not None:
                await lock_candidate_row_for_update(db, candidate_id)
    promotion = (
        await db.execute(
            select(ApprovalRequest)
            .where(
                ApprovalRequest.id == promotion_id,
                ApprovalRequest.kind.in_(_CASE_FLOW_KINDS),
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if promotion is None:
        raise NotFoundError("晋级单不存在")
    return promotion


async def _prune_custom_fields_for_target(
    db: AsyncSession, snapshot: dict[str, Any], *, project_id: int, case_type: str | None
) -> None:
    """D2-04：跨项目合流前按目标项目字段目录归一 custom_fields，丢弃目标项目未定义的键。

    常规更新必须经 ``validate_custom_fields``，而合流直接写回快照会绕过它，产生目标项目
    不认识的字段键（后续编辑 422、导出静默丢值）。只做键归一，不强制必填、不校验已定义键的值
    （不同项目对同一键的选项 / 类型可能不同，不得因此阻塞审批）。
    """
    raw = snapshot.get("custom_fields")
    if not isinstance(raw, dict) or not raw:
        return
    from agent_eval.services.case_workbench.fields import validate_custom_fields

    snapshot["custom_fields"] = await validate_custom_fields(
        db,
        dict(raw),
        case_type=case_type,
        enforce_required=False,
        project_id=int(project_id),
        # R1-A08：合流写回不是对目标项目已软删字段的新写入，历史值保留不报 422。
        incoming_keys=set(),
        drop_unknown=True,
        validate_values=False,
    )


async def _approve_qa_to_dev(
    db: AsyncSession,
    promotion: ApprovalRequest,
    *,
    reviewer: CurrentUser,
    comment: str | None,
) -> PromotionOut:
    """QA → DEV 审批合入：写入 DEV 空间并建立反向血缘。"""
    await _require_target_maintainer(
        db, reviewer, promotion.target_project_id, label="DEV 项目"
    )
    # R3-A06：防御式校验候选状态——已转正 / 已拒绝 / 已回写目标用例的候选不得
    # 再次被审批覆盖 promoted_case_id，避免同一候选生成 QA/DEV 两份无血缘用例。
    candidate: CaseCandidate | None = None
    candidate_id = promotion.source_candidate_id
    if candidate_id is None and str(promotion.resource_type) == "case_candidate":
        candidate_id = promotion.source_candidate_id or promotion.resource_id
    if candidate_id is not None:
        candidate = (
            await db.execute(
                select(CaseCandidate)
                .where(CaseCandidate.id == int(candidate_id))
                .with_for_update()
            )
        ).scalar_one_or_none()
        if candidate is None:
            raise ConflictError("候选坏例不存在，无法完成转交审批")
        if (
            str(candidate.status) in {"PROMOTED", "REJECTED"}
            or candidate.promoted_case_id is not None
        ):
            raise ConflictError("候选坏例已转正或已拒绝，不能再审批通过转交")
    target_project = await db.get(Project, promotion.target_project_id)
    if target_project is None:
        raise NotFoundError("目标 DEV 项目不存在")
    await _require_domain_pair(
        db, promotion.source_project_id, promotion.target_project_id
    )
    # P0-01：源用例只能来自真实 test_case 审批行，或候选已转正关联的 promoted_case_id；
    # 候选未转正时 resource_id 是 CaseCandidate.id，绝不能用于 db.get(TestCase, ...)。
    source_case_id: int | None = None
    if str(promotion.resource_type) == "test_case" and promotion.resource_id is not None:
        source_case_id = int(promotion.resource_id)
    elif candidate is not None and candidate.promoted_case_id is not None:
        source_case_id = int(candidate.promoted_case_id)
    source_case: TestCase | None = None
    if source_case_id is not None:
        source_case = (
            await db.execute(
                select(TestCase)
                .where(TestCase.id == int(source_case_id))
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if source_case is None or source_case.deleted_at is not None:
            raise ConflictError("源用例已删除或不存在，无法完成转交审批")
        if (
            promotion.source_project_id is not None
            and int(source_case.project_id) != int(promotion.source_project_id)
        ):
            raise ConflictError("源用例不属于源项目，无法完成转交审批")
    snapshot = await _remap_references(
        db, promotion.source_snapshot, promotion.target_project_id
    )
    # B-06：审批执行前按 CaseCreate 归一校验快照，非法 case_type / 合约字段直接拒绝。
    gold_queries = snapshot.get("gold_queries")
    snapshot = _normalize_case_snapshot(
        snapshot,
        default_code=f"TRANSFER-{promotion.id}",
        default_name=str(snapshot.get("name") or promotion.title or f"转交用例 {promotion.id}"),
        default_query=str(snapshot.get("query") or promotion.summary or "候选坏例"),
    )
    if gold_queries is not None:
        snapshot["gold_queries"] = gold_queries
    lineage_key = (
        source_case.lineage_key
        if source_case is not None and source_case.lineage_key
        else str(snapshot.get("lineage_key") or uuid.uuid4().hex)
    )
    origin_type = (
        "MINED_FROM_TRACE"
        if candidate_id is not None
        else "PULLED_FROM_QA"
    )
    upstream_case_id = source_case.id if source_case is not None else None
    upstream_revision_version = (
        promotion.source_revision_version if source_case is not None else None
    )

    if promotion.action_type == "CREATE":
        desired_code = str(snapshot.get("code") or f"TRANSFER-{promotion.id}")
        exists = await db.scalar(
            select(TestCase.id).where(
                TestCase.project_id == promotion.target_project_id,
                TestCase.code == desired_code,
            )
        )
        if exists is not None:
            raise ConflictError(
                f"DEV 空间已存在编号 {desired_code}，请退回测试调整编号后重新提交"
            )
        # R1-A14：与 UPDATE / DEV→QA 分支一致，CREATE 合入前按目标项目字段目录归一，
        # 丢弃 DEV 不认识的字段键并保留目标项目已软删同键历史值。
        await _prune_custom_fields_for_target(
            db,
            snapshot,
            project_id=promotion.target_project_id,
            case_type=str(snapshot.get("case_type") or "SINGLE"),
        )
        local_excluded = (
            {
                "id",
                "project_id",
                "code",
                "current_version",
                "deleted_at",
            }
            | (STAGE_LOCAL_FIELDS - {"environment_id"})
        )
        # B-06：CREATE 仅从白名单安全字段构造 TestCase，显式排除受控列（origin_type /
        # case_tier / project_id / id / current_version / created_by / updated_by 等），
        # 杜绝 draft 注入受控列或触发 multiple values for keyword argument。
        from agent_eval.schemas.case import CaseCreate

        safe_case_fields = set(CaseCreate.model_fields)
        fields = {
            key: value
            for key, value in snapshot.items()
            if key in safe_case_fields
            and key in TestCase.__table__.columns
            and key not in local_excluded
        }
        target_review_status = (
            "PENDING"
            if str(snapshot.get("risk_level") or "LOW").upper() == "HIGH"
            else "NOT_REQUIRED"
        )
        target_case = TestCase(
            **fields,
            project_id=promotion.target_project_id,
            code=desired_code,
            status="ACTIVE",
            review_status=target_review_status,
            reviewed_by=None,
            dataset_version=None,
            owner=None,
            snapshot_id=None,
            dedupe_hash=None,
            current_version=1,
            lineage_key=lineage_key,
            upstream_case_id=upstream_case_id,
            upstream_revision_version=upstream_revision_version,
            origin_type=origin_type,
            case_tier="DEV_WORKING",
            created_by=reviewer.username,
            updated_by=reviewer.username,
        )
        db.add(target_case)
        try:
            await db.flush()
        except IntegrityError as exc:
            raise ConflictError(
                f"DEV 空间已存在编号 {desired_code}，请退回测试调整编号后重新提交"
            ) from exc
        # TestCase.dataset_version 列定义了 Python default="v1"，必须在 flush 后显式清空
        await db.execute(
            update(TestCase)
            .where(TestCase.id == target_case.id)
            .values(dataset_version=None)
        )
        target_case.dataset_version = None
        db.add(
            TestCaseRevision(
                case_id=target_case.id,
                project_id=promotion.target_project_id,
                version=1,
                change_type="CREATE",
                operator=reviewer.username,
                summary=f"由 QA 用例流转创建（{promotion.submitted_by}）",
                snapshot=build_snapshot(target_case),
            )
        )
    else:
        target_case = (
            (await db.execute(
                select(TestCase)
                .where(TestCase.id == promotion.target_case_id)
                .with_for_update()
            )).scalars().first()
            if promotion.target_case_id is not None
            else None
        )
        if target_case is None or target_case.project_id != promotion.target_project_id:
            target_case = (
                await db.execute(
                    select(TestCase)
                    .where(
                        TestCase.project_id == promotion.target_project_id,
                        TestCase.lineage_key == lineage_key,
                        TestCase.deleted_at.is_(None),
                    )
                    .order_by(TestCase.id)
                    .limit(1)
                    .with_for_update()
                )
            ).scalar_one_or_none()
        if target_case is None or target_case.deleted_at is not None:
            raise ConflictError("DEV 目标用例已不存在，请退回测试后重新提交")
        baseline = (promotion.gate_report or {}).get("target_version_at_submit")
        if baseline is not None and int(target_case.current_version) != int(baseline):
            raise ConflictError(
                "DEV 用例在审批期间已产生新版本（基线冲突），请退回测试重新提交"
            )
        # 防线 4：UPDATE 合入保留 DEV 既有环境，仅同步业务语义
        before_snapshot = build_snapshot(target_case)
        kept_environment_id = target_case.environment_id
        await _prune_custom_fields_for_target(
            db, snapshot, project_id=promotion.target_project_id, case_type=str(snapshot.get("case_type") or target_case.case_type)
        )
        _apply_snapshot(target_case, snapshot, include_code=False)
        target_case.environment_id = kept_environment_id
        after_snapshot = build_snapshot(target_case)
        invalidated = (
            review_invalidated(before_snapshot, after_snapshot)
            and str(target_case.review_status or "").upper() == "APPROVED"
        )
        if invalidated:
            target_case.review_status = "PENDING"
            target_case.reviewed_by = None
            target_case.dataset_version = None
            promotion._set_detail(review_invalidated=True)
        # B-02：跨阶段 UPDATE 合并复制 HIGH 风险时同步归一化为 PENDING，避免制造 HIGH + NOT_REQUIRED。
        high_review_required = (
            str(target_case.risk_level or "").upper() == "HIGH"
            and str(target_case.review_status or "").upper() == "NOT_REQUIRED"
        )
        if high_review_required:
            target_case.review_status = "PENDING"
            target_case.reviewed_by = None
            target_case.dataset_version = None
            promotion._set_detail(high_risk_review_required=True)
        target_case.origin_type = origin_type
        target_case.case_tier = "DEV_WORKING"
        target_case.upstream_case_id = upstream_case_id
        target_case.upstream_revision_version = upstream_revision_version
        target_case.lineage_key = lineage_key
        target_case.updated_by = reviewer.username
        target_case.current_version += 1
        try:
            await db.flush()
        except IntegrityError as exc:
            # 并发合入 / 唯一约束冲突统一收敛为 409（而非 500）
            raise ConflictError("DEV 目标用例合入冲突，请刷新后重试") from exc
        revision_summary = f"由 QA 用例流转更新 v{promotion.source_revision_version}"
        if invalidated:
            revision_summary += "；内容变更，评审结论自动退回待评审"
        if high_review_required:
            revision_summary += "；风险等级 HIGH，评审状态自动置为待评审"
        db.add(
            TestCaseRevision(
                case_id=target_case.id,
                project_id=promotion.target_project_id,
                version=target_case.current_version,
                change_type="UPDATE",
                operator=reviewer.username,
                summary=revision_summary,
                snapshot=build_snapshot(target_case),
            )
        )
        if invalidated:
            _audit(
                db,
                project_id=promotion.target_project_id,
                domain_id=promotion.domain_id,
                user=reviewer,
                action="case_promotion:review_invalidated",
                resource="test_case",
                resource_id=target_case.id,
                detail={
                    "promotion_id": promotion.id,
                    "direction": "QA_TO_DEV",
                    "case_id": target_case.id,
                    "case_code": target_case.code,
                },
            )
    await _sync_transferred_gold_queries(db, snapshot, target_case, target_project)

    if candidate_id is not None:
        if candidate is None:
            candidate = (
                await db.execute(
                    select(CaseCandidate)
                    .where(CaseCandidate.id == int(candidate_id))
                    .with_for_update()
                )
            ).scalar_one_or_none()
        if candidate is not None:
            # 候选坏例转交审批通过后，源候选池同步转正并回写目标 DEV 用例 ID
            #（R2-D08），维持 promoted_case_id 非空不变量与跨项目血缘可追溯。
            candidate.status = "PROMOTED"
            candidate.promoted_case_id = int(target_case.id)
            candidate.reviewed_by = reviewer.username
        elif candidate is None:
            raise ConflictError("候选坏例不存在，无法完成转交审批")


    promotion.target_case_id = target_case.id
    promotion.status = "APPROVED"
    promotion.reviewer_id = reviewer.id
    promotion.reviewed_by = reviewer.username
    promotion.review_comment = comment
    promotion.reviewed_at = now()

    detail = {
        "promotion_id": promotion.id,
        "direction": "QA_TO_DEV",
        "action_type": promotion.action_type,
        "target_case_id": target_case.id,
        "target_case_code": target_case.code,
        "target_version": target_case.current_version,
        "source_case_id": source_case.id if source_case is not None else None,
        "review_comment": comment,
    }
    _audit(
        db,
        project_id=promotion.target_project_id,
        domain_id=promotion.domain_id,
        user=reviewer,
        action="case_transfer:approved",
        resource="case_promotion",
        resource_id=promotion.id,
        detail=detail,
    )
    _audit(
        db,
        project_id=promotion.source_project_id,
        domain_id=promotion.domain_id,
        user=reviewer,
        action="case_transfer:approved",
        resource="case_promotion",
        resource_id=promotion.id,
        detail=detail,
    )
    if source_case is not None:
        source_case.updated_by = reviewer.username
    # D2-01：合流新增 / 改写了目标用例的模板引用，同步刷新 PromptTemplate.ref_count，
    # 否则目标项目私有模板的删除保护（ref_count>0）被绕过、FK 静默置空。
    await refresh_template_refs(db)
    await db.commit()
    # ARCH-009：通知统一由 ApprovalService._notify_decided 发射。
    return PromotionOut.model_validate(promotion)


async def refresh_case_flow_for_resubmit(
    db: AsyncSession,
    approval: ApprovalRequest,
    operator: CurrentUser,
) -> dict[str, Any]:
    """R2-P1-02 / ANTI-P1-05：CASE 审批单重提时重新执行四道 / 三道门禁。

    门禁不通过时抛出 ``FAILED_PRECONDITION``（409），原审批单保持
    ``CHANGES_REQUESTED`` / ``STALE``，绝不进入 ``PENDING`` 后绕过门禁合入。
    """
    kind = str(approval.kind)
    if kind not in _CASE_FLOW_KINDS:
        raise ValidationError("仅用例流转审批单可以刷新门禁")
    target = (
        await db.get(Project, int(approval.target_project_id))
        if approval.target_project_id is not None
        else None
    )
    if target is None:
        raise ConflictError("目标项目已不存在，无法重新提交")
    target_domain = await db.get(AgentDomain, int(target.domain_id))
    if not target.is_active or target_domain is None or not target_domain.is_active:
        raise ConflictError("目标项目或所属业务域已停用，无法重新提交")
    source_case: TestCase | None = None
    candidate: CaseCandidate | None = None
    direction = "DEV_TO_QA" if kind == ApprovalKind.CASE_PROMOTION.value else "QA_TO_DEV"
    if str(approval.resource_type) == "case_candidate":
        candidate_lookup_id = approval.source_candidate_id or approval.resource_id
        candidate = (
            await lock_candidate_row_for_update(db, int(candidate_lookup_id))
            if candidate_lookup_id is not None
            else None
        )
        if candidate is None:
            raise ConflictError("候选用例已不存在，无法重新提交")
        if candidate.promoted_case_id is not None:
            source_case = await db.get(TestCase, int(candidate.promoted_case_id))
        if source_case is not None and source_case.deleted_at is None:
            snapshot = await _latest_snapshot(db, source_case)
            probe = source_case
            source_revision_version = int(source_case.current_version)
            source_case_id: int | None = int(source_case.id)
        else:
            source_case = None
            draft = candidate.draft if isinstance(candidate.draft, dict) else {}
            snapshot = dict(draft)
            snapshot.setdefault("query", candidate.raw_question)
            snapshot.setdefault("code", f"CANDIDATE-{candidate.id}")
            snapshot.setdefault("name", str(candidate.raw_question or "")[:80])
            snapshot.setdefault("case_type", "SINGLE")
            source_project = (
                await db.get(Project, int(approval.source_project_id))
                if approval.source_project_id is not None
                else None
            )
            if source_project is None:
                raise ConflictError("源项目已不存在，无法重新提交")
            probe = _probe_case_from_snapshot(snapshot, int(source_project.id))
            source_revision_version = 0
            source_case_id = None
        report, evidence = await _run_transfer_gates(db, probe, target)
        lineage = (
            _ensure_lineage(source_case) if source_case is not None else _ensure_lineage(probe)
        )
        source_updated_at = candidate.updated_at
    else:
        source_case = (
            await db.get(TestCase, int(approval.resource_id))
            if approval.resource_id is not None
            else None
        )
        if source_case is None or source_case.deleted_at is not None:
            raise ConflictError("源用例已删除，无法重新提交")
        case_status = str(source_case.status or "").upper()
        if direction == "DEV_TO_QA" and case_status != "ACTIVE":
            raise ValidationError(
                f"用例 {source_case.code} 当前状态为 {source_case.status}，仅支持 ACTIVE 状态的用例申请晋级"
            )
        if direction == "QA_TO_DEV" and case_status == "DISABLED":
            raise ValidationError(
                f"用例 {source_case.code} 已停用（DISABLED），不可下发给开发"
            )
        if direction == "DEV_TO_QA":
            report, evidence = await _run_gates(
                db,
                source_case,
                int(target.id),
                target_domain_id=int(target.domain_id),
                operator=operator,
            )
        else:
            report, evidence = await _run_transfer_gates(db, source_case, target)
        snapshot = await _latest_snapshot(db, source_case)
        lineage = _ensure_lineage(source_case)
        source_revision_version = int(source_case.current_version)
        source_case_id = int(source_case.id)
        source_updated_at = source_case.updated_at

    if not report.get("passed"):
        failed_summary = "；".join(
            f"Gate {g.get('index')}({g.get('name')}): {'、'.join(g.get('issues') or [])}"
            for g in (report.get("gates") or [])
            if isinstance(g, dict) and not g.get("passed")
        )
        raise AppError(
            (
                f"用例流转门禁未通过，请修正后重新提交：{failed_summary}"
                if failed_summary
                else "用例流转门禁未通过，请修正后重新提交"
            ),
            code="FAILED_PRECONDITION",
            status_code=409,
        )
    redacted_snapshot = redact_payload(snapshot)
    return {
        "source_snapshot": redacted_snapshot,
        "gate_report": redact_payload(report),
        "evidence_snapshot": redact_payload(evidence) if evidence is not None else None,
        "action_type": str(report.get("action_type") or "CREATE"),
        "target_case_id": report.get("target_case_id"),
        "result_resource_id": report.get("target_case_id"),
        "source_version": source_revision_version,
        "source_updated_at": source_updated_at,
        "source_hash": canonical_hash(redacted_snapshot),
        "direction": direction,
        "lineage_key": lineage,
        "source_case_id": source_case_id,
        "source_candidate_id": int(candidate.id) if candidate is not None else None,
        "resource_code": str(snapshot.get("code") or "") or None,
    }


async def _verify_promotion_source_locked(
    db: AsyncSession, promotion: ApprovalRequest
) -> TestCase | None:
    """A-03：对源用例加行锁并刷新后，复核版本号与快照摘要是否漂移。"""
    source_case_id = promotion.source_case_id
    if source_case_id is None and promotion.source_candidate_id is not None:
        candidate = await db.get(CaseCandidate, int(promotion.source_candidate_id))
        if candidate is not None and candidate.promoted_case_id is not None:
            source_case_id = int(candidate.promoted_case_id)
    expected_version = int(promotion.source_version or 0)
    if source_case_id is None:
        return None
    source_case = (
        await db.execute(
            select(TestCase)
            .where(TestCase.id == int(source_case_id))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if source_case is None or source_case.deleted_at is not None:
        if expected_version > 0:
            raise ApprovalSourceStaleError("源用例已删除，审批单已置为 STALE")
        return None
    if expected_version > 0 and int(source_case.current_version) != expected_version:
        raise ApprovalSourceStaleError("源用例版本已漂移，审批单已置为 STALE")
    if expected_version > 0 and promotion.source_hash:
        snapshot = redact_payload(await _latest_snapshot(db, source_case))
        if canonical_hash(snapshot) != promotion.source_hash:
            raise ApprovalSourceStaleError("源用例内容摘要已漂移，审批单已置为 STALE")
    return source_case


async def approve_promotion(
    promotion_id: int,
    *,
    project_id: int,
    reviewer: CurrentUser,
    comment: str | None = None,
    preserve_golden: bool = False,
    break_glass: bool = False,
    session: AsyncSession | None = None,
) -> PromotionOut:
    """审批合入流转单。

    ARCH-001 §4.3 / §9.4：``preserve_golden`` 仅在 ``DEV_TO_QA`` 更新既有 ``QA_GOLDEN`` 用例时生效，
    且审批人必须持 ``case:tier_golden``；无权传 ``True`` 返回 403；默认回落 ``QA_BASELINE`` 并写审计提示。
    ``UPDATE`` 合入强制保留目标阶段既有 ``environment_id``（DEV 私有环境永不带入 QA，反之亦然）。
    """
    async with _case_flow_session(session) as db:
        promotion = await _load_promotion_for_update(db, promotion_id)
        if int(project_id) != promotion.target_project_id:
            raise ForbiddenError("只能在流转目标项目内评审该流转单")
        if promotion.status != "PENDING":
            raise ConflictError("仅待评审的流转单可以批准")
        _forbid_self_review(promotion, reviewer, break_glass=break_glass)
        # A-04：审批执行时实时复核源 / 目标项目与业务域仍活跃。
        if await inactive_scope_reason(db, promotion) is not None:
            raise ApprovalSourceStaleError("审批关联项目或业务域已停用，审批单已置为 STALE")
        # A-03：锁源用例并复核 current_version / 快照哈希，漂移则不得合入。
        source_case_locked = await _verify_promotion_source_locked(db, promotion)
        if preserve_golden and not (
            promotion.direction == "DEV_TO_QA" and promotion.action_type == "UPDATE"
        ):
            raise ValidationError("preserve_golden 仅适用于 DEV→QA 更新既有黄金用例的流转单")
        if preserve_golden:
            target_project_row = await db.get(Project, promotion.target_project_id)
            if target_project_row is not None:
                reviewer_perms, _ = await compute_project_permissions(
                    db, reviewer, target_project_row
                )
                if "case:tier_golden" not in reviewer_perms:
                    raise ForbiddenError("保留 QA_GOLDEN 需要 case:tier_golden 权限")
        if promotion.direction == "QA_TO_DEV":
            return await _approve_qa_to_dev(
                db, promotion, reviewer=reviewer, comment=comment
            )
        tier_note: str | None = None
        await _require_target_maintainer(db, reviewer, promotion.target_project_id)
        source_case = source_case_locked or await db.get(TestCase, promotion.source_case_id)
        if source_case is None or source_case.deleted_at is not None:
            raise ConflictError("源 Dev 用例已删除，无法晋级")
        target_project = await db.get(Project, promotion.target_project_id)
        if target_project is None:
            raise NotFoundError("目标 QA 项目不存在")
        await _require_domain_pair(
            db, promotion.source_project_id, promotion.target_project_id
        )
        _ensure_lineage(source_case)
        snapshot = await _remap_references(
            db, promotion.source_snapshot, promotion.target_project_id
        )
        gold_queries = snapshot.get("gold_queries")
        snapshot = _normalize_case_snapshot(
            snapshot,
            default_code=source_case.code,
            default_name=source_case.name,
            default_query=source_case.query,
        )
        if gold_queries is not None:
            snapshot["gold_queries"] = gold_queries

        if promotion.action_type == "CREATE":
            desired_code = str(snapshot.get("code") or source_case.code)
            exists = await db.scalar(
                select(TestCase.id).where(
                    TestCase.project_id == promotion.target_project_id,
                    TestCase.code == desired_code,
                )
            )
            if exists is not None:
                raise ConflictError(
                    f"QA 空间已存在编号 {desired_code}，请退回开发调整编号后重新提交"
                )
            local_excluded = (
                {
                    "id",
                    "project_id",
                    "code",
                    "current_version",
                    "deleted_at",
                }
                | (STAGE_LOCAL_FIELDS - {"environment_id"})
            )
            await _prune_custom_fields_for_target(
                db,
                snapshot,
                project_id=promotion.target_project_id,
                case_type=str(snapshot.get("case_type") or "SINGLE"),
            )
            case_fields = {
                key: value
                for key, value in snapshot.items()
                if key in TestCase.__table__.columns and key not in local_excluded
            }
            target_review_status = (
                "PENDING"
                if str(snapshot.get("risk_level") or "LOW").upper() == "HIGH"
                else "NOT_REQUIRED"
            )
            target_case = TestCase(
                **case_fields,
                project_id=promotion.target_project_id,
                code=desired_code,
                status="ACTIVE",
                review_status=target_review_status,
                reviewed_by=None,
                dataset_version=None,
                owner=None,
                snapshot_id=None,
                dedupe_hash=None,
                current_version=1,
                lineage_key=source_case.lineage_key,
                upstream_case_id=None,
                upstream_revision_version=None,
                origin_type="PROMOTED_FROM_DEV",
                case_tier="QA_BASELINE",
                created_by=reviewer.username,
                updated_by=reviewer.username,
            )
            db.add(target_case)
            try:
                await db.flush()
            except IntegrityError as exc:
                # 并发/期间新增同 code 用例时，唯一索引冲突必须转 409，不能冒泡成 500。
                raise ConflictError(
                    f"QA 空间已存在编号 {desired_code}，请退回开发调整编号后重新提交"
                ) from exc
            # TestCase.dataset_version 列定义了 Python default="v1"，必须在 flush 后显式清空
            await db.execute(
                update(TestCase)
                .where(TestCase.id == target_case.id)
                .values(dataset_version=None)
            )
            target_case.dataset_version = None
            db.add(
                TestCaseRevision(
                    case_id=target_case.id,
                    project_id=promotion.target_project_id,
                    version=1,
                    change_type="CREATE",
                    operator=reviewer.username,
                    summary=f"晋级自 Dev 用例 {source_case.code} v{promotion.source_revision_version}",
                    snapshot=build_snapshot(target_case),
                )
            )
            promotion.target_case_id = target_case.id
        else:
            # P3-03：对目标用例加行锁，避免两张并发流转单同时更新同一 QA 用例导致版本号 / 唯一约束 500
            target_case = (
                (
                    await db.execute(
                        select(TestCase)
                        .where(TestCase.id == promotion.target_case_id)
                        .with_for_update()
                    )
                ).scalar_one_or_none()
                if promotion.target_case_id is not None
                else None
            )
            if target_case is None or target_case.project_id != promotion.target_project_id:
                target_case = (
                    await db.execute(
                        select(TestCase)
                        .where(
                            TestCase.project_id == promotion.target_project_id,
                            TestCase.lineage_key == source_case.lineage_key,
                            TestCase.deleted_at.is_(None),
                        )
                        .order_by(TestCase.id)
                        .limit(1)
                        .with_for_update(skip_locked=True)
                    )
                ).scalar_one_or_none()
                if target_case is None and promotion.target_case_id is None:
                    # 可能只是被另一张并发流转单短暂锁定：按版本冲突处理，提示稍后重试
                    locked = (
                        await db.execute(
                            select(TestCase.id).where(
                                TestCase.project_id == promotion.target_project_id,
                                TestCase.lineage_key == source_case.lineage_key,
                                TestCase.deleted_at.is_(None),
                            )
                        )
                    ).scalar_one_or_none()
                    if locked is not None:
                        raise ConflictError("目标 QA 用例正在被其他流转单处理，请稍后重试")
            if target_case is None or target_case.deleted_at is not None:
                raise ConflictError("目标 QA 用例已不存在，请退回开发后重新提交")
            baseline = (promotion.gate_report or {}).get("target_version_at_submit")
            if baseline is not None and int(target_case.current_version) != int(baseline):
                raise ConflictError(
                    "QA 用例在评审期间已产生新版本（基线冲突），请退回开发重新提交"
                )
            # 防线 4：UPDATE 合入保留目标阶段既有环境，DEV 个人 / 私有环境永不带入 QA
            before_snapshot = build_snapshot(target_case)
            kept_environment_id = target_case.environment_id
            await _prune_custom_fields_for_target(
                db,
                snapshot,
                project_id=promotion.target_project_id,
                case_type=str(snapshot.get("case_type") or target_case.case_type),
            )
            _apply_snapshot(target_case, snapshot, include_code=False)
            target_case.environment_id = kept_environment_id
            after_snapshot = build_snapshot(target_case)
            invalidated = (
                review_invalidated(before_snapshot, after_snapshot)
                and str(target_case.review_status or "").upper() == "APPROVED"
            )
            if invalidated:
                target_case.review_status = "PENDING"
                target_case.reviewed_by = None
                target_case.dataset_version = None
                promotion._set_detail(review_invalidated=True)
            # B-02：DEV→QA UPDATE 合入复制 HIGH 风险时同样强制归一化为待评审。
            high_review_required = (
                str(target_case.risk_level or "").upper() == "HIGH"
                and str(target_case.review_status or "").upper() == "NOT_REQUIRED"
            )
            if high_review_required:
                target_case.review_status = "PENDING"
                target_case.reviewed_by = None
                target_case.dataset_version = None
                promotion._set_detail(high_risk_review_required=True)
            target_case.origin_type = "PROMOTED_FROM_DEV"
            if target_case.case_tier == "QA_GOLDEN":
                if preserve_golden:
                    tier_note = "preserve_golden=true，保留 QA_GOLDEN"
                else:
                    target_case.case_tier = "QA_BASELINE"
                    tier_note = "既有 QA_GOLDEN 用例被更新，未显式勾选 preserve_golden，回落 QA_BASELINE"
            else:
                target_case.case_tier = "QA_BASELINE"
            target_case.upstream_case_id = None
            target_case.upstream_revision_version = None
            target_case.updated_by = reviewer.username
            target_case.current_version += 1
            try:
                await db.flush()
            except IntegrityError as exc:
                # 并发流转单同时指向同一目标用例：唯一约束冲突转 409 业务错误
                raise ConflictError(
                    "目标 QA 用例正在被其他流转单更新，请稍后重试"
                ) from exc
            revision_summary = (
                f"晋级更新自 Dev 用例 {source_case.code} v{promotion.source_revision_version}"
            )
            if invalidated:
                revision_summary += "；内容变更，评审结论自动退回待评审"
            if high_review_required:
                revision_summary += "；风险等级 HIGH，评审状态自动置为待评审"
            db.add(
                TestCaseRevision(
                    case_id=target_case.id,
                    project_id=promotion.target_project_id,
                    version=target_case.current_version,
                    change_type="UPDATE",
                    operator=reviewer.username,
                    summary=revision_summary,
                    snapshot=build_snapshot(target_case),
                )
            )
            if invalidated:
                _audit(
                    db,
                    project_id=promotion.target_project_id,
                    domain_id=promotion.domain_id,
                    user=reviewer,
                    action="case_promotion:review_invalidated",
                    resource="test_case",
                    resource_id=target_case.id,
                    detail={
                        "promotion_id": promotion.id,
                        "direction": "DEV_TO_QA",
                        "case_id": target_case.id,
                        "case_code": target_case.code,
                    },
                )
            promotion.target_case_id = target_case.id

        await _sync_transferred_gold_queries(db, snapshot, target_case, target_project)
        source_case.upstream_case_id = target_case.id
        source_case.upstream_revision_version = target_case.current_version
        source_case.updated_by = reviewer.username

        promotion.status = "APPROVED"
        promotion.reviewer_id = reviewer.id
        promotion.reviewed_by = reviewer.username
        promotion.review_comment = comment
        promotion.reviewed_at = now()

        detail = {
            "promotion_id": promotion.id,
            "action_type": promotion.action_type,
            "target_case_id": target_case.id,
            "target_case_code": target_case.code,
            "target_version": target_case.current_version,
            "source_case_id": source_case.id,
            "source_case_code": source_case.code,
            "review_comment": comment,
            "preserve_golden": bool(preserve_golden),
            "tier_note": tier_note,
        }
        _audit(
            db,
            project_id=promotion.target_project_id,
            domain_id=promotion.domain_id,
            user=reviewer,
            action="case_promotion:approved",
            resource="case_promotion",
            resource_id=promotion.id,
            detail=detail,
        )
        _audit(
            db,
            project_id=promotion.source_project_id,
            domain_id=promotion.domain_id,
            user=reviewer,
            action="case_promotion:approved",
            resource="case_promotion",
            resource_id=promotion.id,
            detail=detail,
        )
        # D2-01：CREATE / UPDATE 合流都会改变目标项目模板的引用关系，提交前刷新引用计数。
        await refresh_template_refs(db)
        await db.commit()
        # ARCH-009：通知统一由 ApprovalService._notify_decided 发射。
        return PromotionOut.model_validate(promotion)


async def _review_decision(
    promotion_id: int,
    *,
    project_id: int,
    reviewer: CurrentUser,
    comment: str | None,
    status: str,
    action: str,
) -> PromotionOut:
    if status == "CHANGES_REQUESTED" and not (comment or "").strip():
        raise ValidationError("退回修改必须填写评审意见")
    async with open_bypass_session() as db:
        promotion = await _load_promotion_for_update(db, promotion_id)
        if int(project_id) != promotion.target_project_id:
            raise ForbiddenError("只能在流转目标项目内评审该流转单")
        if promotion.status != "PENDING":
            raise ConflictError("仅待评审的流转单可以评审")
        _forbid_self_review(promotion, reviewer)
        await _require_target_maintainer(
            db,
            reviewer,
            promotion.target_project_id,
            label="DEV 项目" if promotion.direction == "QA_TO_DEV" else "QA 项目",
        )
        promotion.status = status
        promotion.reviewer_id = reviewer.id
        promotion.reviewed_by = reviewer.username
        promotion.review_comment = comment
        promotion.reviewed_at = now()
        _audit(
            db,
            project_id=promotion.source_project_id,
            domain_id=promotion.domain_id,
            user=reviewer,
            action=action,
            resource="case_promotion",
            resource_id=promotion.id,
            detail={
                "promotion_id": promotion.id,
                "direction": promotion.direction,
                "source_case_id": promotion.source_case_id,
                "review_comment": comment,
                "status": status,
            },
        )
        await db.commit()
        # ARCH-009：统一走 ApprovalService 的 approval.* 通知。
        return PromotionOut.model_validate(promotion)


async def withdraw_promotion(
    promotion_id: int, *, project_id: int, operator: CurrentUser
) -> PromotionOut:
    """发起方撤回待审批流转单；仅源项目负责人/维护者或提交本人可操作。"""
    async with open_bypass_session() as db:
        promotion = await _load_promotion_for_update(db, promotion_id)
        if int(project_id) != promotion.source_project_id:
            raise ForbiddenError("只能在流转发起项目内撤回该流转单")
        if promotion.status != "PENDING":
            raise ConflictError("仅待审批的流转单可以撤回")

        # 发起方项目负责人 / 维护者（case_flow:promote_approve）或提交本人可撤回；不再硬编码角色名
        source_perms = await _project_permissions(db, operator, promotion.source_project_id)
        if (
            not is_platform_admin(operator)
            and promotion.submitted_by != operator.username
            and CASE_FLOW_PROMOTE_APPROVE not in source_perms
        ):
            raise ForbiddenError("仅提交人或发起项目负责人可以撤回流转单")

        promotion.status = "WITHDRAWN"
        promotion.reviewer_id = operator.id
        promotion.reviewed_by = operator.username
        promotion.review_comment = "发起方撤回"
        promotion.reviewed_at = now()
        _audit(
            db,
            project_id=promotion.source_project_id,
            domain_id=promotion.domain_id,
            user=operator,
            action=(
                "case_promotion:withdrawn"
                if promotion.direction == "DEV_TO_QA"
                else "case_transfer:withdrawn"
            ),
            resource="case_promotion",
            resource_id=promotion.id,
            detail={
                "promotion_id": promotion.id,
                "direction": promotion.direction,
                "source_case_id": promotion.source_case_id,
                "source_candidate_id": promotion.source_candidate_id,
            },
        )
        await db.commit()
        # ARCH-009：统一走 ApprovalService 的 approval.withdrawn 通知。
        return PromotionOut.model_validate(promotion)


async def request_changes_promotion(
    promotion_id: int, *, project_id: int, reviewer: CurrentUser, comment: str
) -> PromotionOut:
    return await _review_decision(
        promotion_id,
        project_id=project_id,
        reviewer=reviewer,
        comment=comment,
        status="CHANGES_REQUESTED",
        action="case_promotion:changes_requested",
    )


async def reject_promotion(
    promotion_id: int,
    *,
    project_id: int,
    reviewer: CurrentUser,
    comment: str | None = None,
) -> PromotionOut:
    return await _review_decision(
        promotion_id,
        project_id=project_id,
        reviewer=reviewer,
        comment=comment,
        status="REJECTED",
        action="case_promotion:rejected",
    )


# ---------------------------------------------------------------------- #
# 查询
# ---------------------------------------------------------------------- #
_CASE_READ_PERMS: frozenset[str] = frozenset(
    {"case:read", "case_flow:pull", "case_flow:promote_submit", "case_flow:promote_approve"}
)


async def _require_case_read(db: AsyncSession, operator: CurrentUser, project_id: int) -> None:
    """流转单查询统一鉴权：需具备项目 ``case:read``（或任一 ``case_flow:*``）权限。"""
    perms = await _project_permissions(db, operator, int(project_id))
    if not (perms & _CASE_READ_PERMS):
        raise ForbiddenError("缺少项目权限 case:read")


async def list_promotions(
    db: AsyncSession,
    project_id: int,
    *,
    operator: CurrentUser | None = None,
    status: str | None = None,
    direction: str | None = None,
    box: str | None = None,
    page: int = 1,
    page_size: int = 20,
) -> PromotionList:
    if operator is not None:
        await _require_case_read(db, operator, project_id)
    conditions: list[Any] = [
        ApprovalRequest.kind.in_(_CASE_FLOW_KINDS),
        or_(
            ApprovalRequest.source_project_id == project_id,
            ApprovalRequest.target_project_id == project_id,
        ),
    ]
    if status:
        conditions.append(ApprovalRequest.status == status)
    if box == "incoming":
        conditions.append(ApprovalRequest.target_project_id == project_id)
    elif box == "outgoing":
        conditions.append(ApprovalRequest.source_project_id == project_id)
    elif direction in {"submitted", "review"}:
        # 兼容旧前端：submitted=我发起的，review=待我审批
        conditions.append(
            ApprovalRequest.source_project_id == project_id
            if direction == "submitted"
            else ApprovalRequest.target_project_id == project_id
        )
    elif direction in {"DEV_TO_QA", "QA_TO_DEV"}:
        conditions.append(ApprovalRequest.detail_json["direction"].as_string() == direction)
    total = int(
        (
            await db.execute(
                select(func.count()).select_from(ApprovalRequest).where(*conditions)
            )
        ).scalar_one()
    )
    rows = (
        await db.execute(
            select(ApprovalRequest)
            .where(*conditions)
            .order_by(ApprovalRequest.created_at.desc(), ApprovalRequest.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).scalars().all()
    return PromotionList(
        items=[PromotionOut.model_validate(row) for row in rows],
        total=total,
        page=page,
        page_size=page_size,
    )


async def get_promotion_detail(
    promotion_id: int, *, project_id: int, operator: CurrentUser | None = None
) -> PromotionDetail:
    async with open_bypass_session() as db:
        promotion = await db.get(ApprovalRequest, promotion_id)
        if promotion is None or promotion.kind not in _CASE_FLOW_KINDS:
            raise NotFoundError("晋级单不存在")
        if project_id not in (
            promotion.source_project_id,
            promotion.target_project_id,
        ):
            raise ForbiddenError("无权查看该晋级单")
        if operator is not None:
            await _require_case_read(db, operator, project_id)
        target_snapshot: dict[str, Any] | None = None
        diff: list[dict[str, Any]] = []
        semantic_diff: list[dict[str, Any]] = []
        target_case_tier: str | None = None
        redacted = False
        had_diff: bool | None = None
        had_semantic_diff: bool | None = None
        if promotion.target_case_id is not None:
            target_case = await db.get(TestCase, promotion.target_case_id)
            if target_case is not None:
                target_snapshot = await _latest_snapshot(db, target_case)
                diff = diff_snapshots(target_snapshot, promotion.source_snapshot)
                semantic_diff = semantic_diff_snapshots(target_snapshot, promotion.source_snapshot)
                had_diff = bool(diff) or None
                had_semantic_diff = bool(semantic_diff) or None
                can_read_target = operator is None or await _can_read_project_cases(
                    db, operator, int(target_case.project_id)
                )
                if target_case.case_tier == "QA_GOLDEN" and not can_read_target:
                    # P0-06 黄金集盲测：无 QA 读权者仅得到变更布尔态，不返回快照 / Diff
                    redacted = True
                    target_snapshot = None
                    diff = []
                    semantic_diff = []
                else:
                    target_case_tier = str(target_case.case_tier) if target_case.case_tier else None
        detail = PromotionDetail.model_validate(promotion)
        detail.target_snapshot = target_snapshot
        detail.diff = diff
        detail.semantic_diff = semantic_diff
        detail.target_case_tier = target_case_tier
        detail.target_snapshot_redacted = redacted
        detail.has_diff = had_diff
        detail.has_semantic_diff = had_semantic_diff
        return detail


async def get_promotion_evidence_trace(
    promotion_id: int, *, project_id: int, operator: CurrentUser | None = None
) -> PromotionEvidenceTrace:
    """审批人受控查看流转单附带的对方空间 Trace。

    不要求审批人在对方项目具备成员权限：先校验其能访问该流转单，再在
    bypass 短事务内按单据绑定的 trace_uid 定向读取一条执行记录，并复用
    冷热分离读取逻辑（trace_expired 时优雅降级到 PG 热数据）。
    请求 / 响应报文统一经 ``mask_nested`` + ``redact_secrets`` 脱敏，不泄露环境密钥。
    """
    async with open_bypass_session() as db:
        promotion = await db.get(ApprovalRequest, promotion_id)
        if promotion is None or promotion.kind not in _CASE_FLOW_KINDS:
            raise NotFoundError("晋级单不存在")
        if project_id not in (
            promotion.source_project_id,
            promotion.target_project_id,
        ):
            raise ForbiddenError("无权查看该晋级单")
        if operator is not None:
            await _require_case_read(db, operator, project_id)

        evidence = promotion.evidence_snapshot or {}
        trace_uid = promotion.attached_trace_uid or (
            str(evidence.get("trace_uid")) if evidence.get("trace_uid") else None
        )
        if not trace_uid:
            raise NotFoundError("该流转单未附带可查看的 Trace")

        record = (
            await db.execute(
                select(ExecutionRecord)
                .options(selectinload(ExecutionRecord.turns))
                .where(
                    ExecutionRecord.trace_uid == trace_uid,
                    ExecutionRecord.project_id.in_(
                        [promotion.source_project_id, promotion.target_project_id]
                    ),
                )
                .order_by(ExecutionRecord.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if record is None:
            raise NotFoundError("流转单绑定的执行记录不存在或已过保留期")

        owner = await db.get(Project, int(record.project_id))
        if owner is None:
            raise NotFoundError("Trace 所属项目不存在")
        domain_code = await db.scalar(
            select(AgentDomain.code).where(AgentDomain.id == owner.domain_id)
        )

        stage_token = current_project_stage_var.set(owner.stage)
        domain_token = current_domain_code_var.set(
            str(domain_code) if domain_code else None
        )
        try:
            await hydrate_execution_detail(db, record, record.turns)
        finally:
            current_domain_code_var.reset(domain_token)
            current_project_stage_var.reset(stage_token)

        # 请求 / 响应报文可能含环境密钥与敏感头：统一递归脱敏后再返回
        secret_values = await _collect_env_secret_values(db)

        def _redact_payload(value: Any) -> Any:
            if value is None:
                return None
            return redact_secrets(mask_nested(value), secret_values)

        turns = [
            {
                "turn": turn.turn_index,
                "query": turn.query,
                "final_answer": turn.final_answer,
                "request": _redact_payload(turn.request_payload),
                "response": _redact_payload(turn.response_raw),
            }
            for turn in sorted(record.turns, key=lambda item: item.turn_index)
        ]
        snapshot = record.case_snapshot if isinstance(record.case_snapshot, dict) else {}
        return PromotionEvidenceTrace(
            promotion_id=promotion.id,
            execution_id=record.id,
            project_id=owner.id,
            project_code=owner.code,
            trace_uid=trace_uid,
            trace_expired=bool(getattr(record, "trace_expired", False)),
            case_code=str(snapshot.get("code")) if snapshot.get("code") else None,
            case_name=str(snapshot.get("name")) if snapshot.get("name") else None,
            status=(
                record.status.value
                if hasattr(record.status, "value")
                else str(record.status)
                if record.status
                else None
            ),
            pass_flag=record.pass_flag,
            total_score=record.total_score,
            error_message=record.error_message,
            turns=turns,
            note=(
                "Trace 文件已过保留期，当前仅展示 PG 热数据"
                if getattr(record, "trace_expired", False)
                else None
            ),
        )


async def invalidate_pending_flows_for_deleted_cases(
    case_ids: list[int],
    *,
    operator: CurrentUser | None = None,
) -> int:
    """用例软删除后联动将在途 PENDING 的流转审批单置为 STALE，避免僵尸单卡锁或审批时 409。"""
    cleaned_ids = list({int(cid) for cid in case_ids if cid})
    if not cleaned_ids:
        return 0
    async with open_bypass_session() as db:
        rows = (
            await db.execute(
                select(ApprovalRequest)
                .where(
                    ApprovalRequest.kind.in_(_CASE_FLOW_KINDS),
                    ApprovalRequest.status == "PENDING",
                    or_(
                        (ApprovalRequest.resource_type == "test_case")
                        & ApprovalRequest.resource_id.in_(cleaned_ids),
                        ApprovalRequest.result_resource_id.in_(cleaned_ids),
                    ),
                )
                .order_by(ApprovalRequest.id)
                .with_for_update()
            )
        ).scalars().all()
        if not rows:
            return 0
        for row in rows:
            row.status = "STALE"
            row.last_error = "关联用例已被删除，流转单已失效"
            write_audit(
                db,
                project_id=row.target_project_id or row.source_project_id,
                domain_id=row.target_domain_id or row.source_domain_id,
                user=operator,
                action="approval.stale",
                resource="approval_request",
                resource_id=int(row.id),
                detail={
                    "kind": row.kind,
                    "approval_id": int(row.id),
                    "reason": "case_soft_deleted",
                    "deleted_case_ids": cleaned_ids,
                },
            )
        await db.commit()
    # D3-03：源用例被删除导致流转单失效，同样必须通知申请人（可重新提交）。
    if rows:
        from agent_eval.services.approvals.service import ApprovalService

        service = ApprovalService()
        for row in rows:
            await service._notify_decided(row, operator, "stale")
    return len(rows)
