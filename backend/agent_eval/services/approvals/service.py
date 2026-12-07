"""ARCH-009 统一审批引擎。

唯一审批表 ``approval_request`` · 唯一 8 状态机 · 行锁 / dedupe 幂等 ·
实时三层 RBAC · 防自审 · STALE 漂移 · 完整审计与统一通知。
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.core.asset_scope import can_manage_domain_assets
from agent_eval.core.audit import write_audit
from agent_eval.core.authz import has_platform_permission, is_platform_admin
from agent_eval.core.config import settings
from agent_eval.core.context import CurrentUser, ProjectInfo, current_project_var
from agent_eval.core.exceptions import (
    AppError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    ValidationError,
)
from agent_eval.core.logging import get_logger
from agent_eval.core.project_scope import (
    compute_domain_permissions,
    compute_project_permissions,
)
from agent_eval.db.base import now
from agent_eval.db.session import open_bypass_session
from agent_eval.models.approval import ApprovalRequest
from agent_eval.models.enums import (
    APPROVAL_RESUBMITTABLE_STATUSES,
    APPROVAL_WITHDRAWABLE_STATUSES,
    ApprovalCategory,
    ApprovalKind,
    ApprovalStatus,
)
from agent_eval.models.user import SysAuditLog
from agent_eval.models.workspace import AgentDomain, Project
from agent_eval.services.approvals.handlers import handler_for
from agent_eval.services.approvals.handlers.base import ReviewAction, redact_payload

logger = get_logger(__name__)

_CATEGORY_BY_KIND: dict[str, str] = {
    ApprovalKind.ASSET_PUBLISH.value: ApprovalCategory.ASSET.value,
    ApprovalKind.ASSET_PROMOTE_PLATFORM.value: ApprovalCategory.ASSET.value,
    ApprovalKind.ENV_SHARE_IN_PROJECT.value: ApprovalCategory.ASSET.value,
    ApprovalKind.CASE_PROMOTION.value: ApprovalCategory.CASE.value,
    ApprovalKind.CASE_TRANSFER.value: ApprovalCategory.CASE.value,
    ApprovalKind.JOIN_PROJECT.value: ApprovalCategory.ACCESS.value,
    ApprovalKind.UPGRADE_PROJECT_ROLE.value: ApprovalCategory.ACCESS.value,
    ApprovalKind.JOIN_DOMAIN.value: ApprovalCategory.ACCESS.value,
    ApprovalKind.UPGRADE_DOMAIN_ROLE.value: ApprovalCategory.ACCESS.value,
    ApprovalKind.DOMAIN_REGISTRATION.value: ApprovalCategory.ACCESS.value,
    ApprovalKind.USER_REGISTRATION.value: ApprovalCategory.ACCESS.value,
}

_SUBMITTED_EVENT_BY_KIND: dict[str, str] = {
    ApprovalKind.CASE_PROMOTION.value: "approval.case_flow_submitted",
    ApprovalKind.CASE_TRANSFER.value: "approval.case_flow_submitted",
    ApprovalKind.ASSET_PUBLISH.value: "approval.asset_publish_requested",
    ApprovalKind.ASSET_PROMOTE_PLATFORM.value: "approval.asset_promote_requested",
    ApprovalKind.ENV_SHARE_IN_PROJECT.value: "approval.env_share_requested",
    ApprovalKind.JOIN_PROJECT.value: "approval.project_access_requested",
    ApprovalKind.UPGRADE_PROJECT_ROLE.value: "approval.project_access_requested",
    ApprovalKind.JOIN_DOMAIN.value: "approval.domain_access_requested",
    ApprovalKind.UPGRADE_DOMAIN_ROLE.value: "approval.domain_access_requested",
    ApprovalKind.DOMAIN_REGISTRATION.value: "approval.domain_registration_requested",
    ApprovalKind.USER_REGISTRATION.value: "approval.user_registration_requested",
}

#: 默认不过期的审批类型（ARCH-009 §4.3）
_NO_EXPIRY_KINDS: frozenset[str] = frozenset(
    {ApprovalKind.CASE_PROMOTION.value, ApprovalKind.CASE_TRANSFER.value, ApprovalKind.USER_REGISTRATION.value}
)


def _project_info(project: Project) -> ProjectInfo:
    return ProjectInfo(
        id=int(project.id),
        code=str(project.code),
        stage=str(project.stage),
        domain_id=int(project.domain_id),
    )


class _project_scope_ctx:
    """在执行 Handler 时提供 ``current_project_var``（不改变 RLS GUC）。"""

    def __init__(self, info: ProjectInfo | None) -> None:
        self.info = info
        self._token: Any = None

    def __enter__(self) -> None:
        if self.info is not None:
            self._token = current_project_var.set(self.info)

    def __exit__(self, *exc: object) -> None:
        if self._token is not None:
            current_project_var.reset(self._token)


class ApprovalService:
    """唯一审批入口。所有查询/写入都在受控 bypass 会话内完成，随后实时 RBAC 过滤。"""

    # ------------------------------------------------------------------ #
    # 基础设施
    # ------------------------------------------------------------------ #
    async def _session(self, db: AsyncSession | None):
        if db is not None:
            return db
        return open_bypass_session()

    async def _load(
        self, db: AsyncSession, approval_id: int, *, for_update: bool = False
    ) -> ApprovalRequest:
        stmt = select(ApprovalRequest).where(ApprovalRequest.id == int(approval_id))
        if for_update:
            stmt = stmt.with_for_update()
        row = (await db.execute(stmt)).scalar_one_or_none()
        if row is None:
            raise NotFoundError("审批单不存在")
        return row

    async def _project_permissions(
        self, db: AsyncSession, user: CurrentUser, project_id: int | None
    ) -> frozenset[str]:
        if project_id is None:
            return frozenset()
        project = await db.get(Project, int(project_id))
        if project is None or not project.is_active:
            return frozenset()
        try:
            perms, _ = await compute_project_permissions(db, user, project)
        except AppError:
            return frozenset()
        return perms

    async def _domain_permissions(
        self, db: AsyncSession, user: CurrentUser, domain_id: int | None
    ) -> frozenset[str]:
        if domain_id is None:
            return frozenset()
        domain = await db.get(AgentDomain, int(domain_id))
        if domain is None or not domain.is_active:
            return frozenset()
        return await compute_domain_permissions(db, user, int(domain_id))

    async def can_review(
        self, db: AsyncSession, approval: ApprovalRequest, user: CurrentUser
    ) -> bool:
        kind = str(approval.kind)
        if kind == ApprovalKind.ASSET_PUBLISH.value:
            return (
                approval.target_domain_id is not None
                and await can_manage_domain_assets(
                    db, user, int(approval.target_domain_id)
                )
            )
        if kind == ApprovalKind.ASSET_PROMOTE_PLATFORM.value:
            return is_platform_admin(user)
        if kind == ApprovalKind.ENV_SHARE_IN_PROJECT.value:
            perms = await self._project_permissions(
                db, user, approval.target_project_id
            )
            return "env:manage_shared" in perms
        if kind in (
            ApprovalKind.CASE_PROMOTION.value,
            ApprovalKind.CASE_TRANSFER.value,
        ):
            perms = await self._project_permissions(
                db, user, approval.target_project_id
            )
            return "case_flow:promote_approve" in perms
        if kind in (
            ApprovalKind.JOIN_PROJECT.value,
            ApprovalKind.UPGRADE_PROJECT_ROLE.value,
        ):
            perms = await self._project_permissions(
                db, user, approval.target_project_id
            )
            return "project:members:manage" in perms
        if kind in (
            ApprovalKind.JOIN_DOMAIN.value,
            ApprovalKind.UPGRADE_DOMAIN_ROLE.value,
        ):
            perms = await self._domain_permissions(
                db, user, approval.target_domain_id
            )
            return "domain:members:manage" in perms
        if kind == ApprovalKind.DOMAIN_REGISTRATION.value:
            return has_platform_permission(user, "domain:manage")
        if kind == ApprovalKind.USER_REGISTRATION.value:
            return has_platform_permission(user, "user:write")
        return False

    async def _assert_reviewer(
        self,
        db: AsyncSession,
        approval: ApprovalRequest,
        user: CurrentUser,
        *,
        break_glass: bool = False,
    ) -> None:
        is_self = (
            approval.requested_by_id is not None
            and int(approval.requested_by_id) == int(user.id)
        )
        if is_self and not (is_platform_admin(user) and break_glass):
            raise ForbiddenError(
                "禁止审批自己发起的申请", code="SELF_APPROVAL_FORBIDDEN"
            )
        if (
            approval.category == ApprovalCategory.ACCESS.value
            and user.is_pat
            and not user.is_global_admin_token
        ):
            raise ForbiddenError(
                "项目级 / 个人令牌不能审批 ACCESS 类申请",
                code="PAT_ACCESS_APPROVAL_FORBIDDEN",
            )
        if not await self.can_review(db, approval, user):
            raise ForbiddenError("当前账号不具备该审批单的处置权限")

    async def _project_for_context(
        self, db: AsyncSession, approval: ApprovalRequest
    ) -> Project | None:
        for project_id in (
            approval.target_project_id,
            approval.source_project_id,
        ):
            if project_id is not None:
                project = await db.get(Project, int(project_id))
                if project is not None:
                    return project
        domain_id = approval.target_domain_id or approval.source_domain_id
        if domain_id is not None:
            return await db.scalar(
                select(Project)
                .where(Project.domain_id == int(domain_id), Project.is_active.is_(True))
                .order_by(Project.stage.desc(), Project.id)
                .limit(1)
            )
        return None

    async def _audit(
        self,
        db: AsyncSession,
        approval: ApprovalRequest,
        user: CurrentUser | None,
        action: str,
        *,
        detail: dict[str, Any] | None = None,
        success: bool = True,
    ) -> None:
        write_audit(
            db,
            project_id=approval.target_project_id or approval.source_project_id,
            domain_id=approval.target_domain_id or approval.source_domain_id,
            user=user,
            action=action,
            resource="approval_request",
            resource_id=int(approval.id),
            detail=redact_payload(detail or {}),
            success=success,
        )

    async def _emit(
        self,
        approval: ApprovalRequest,
        event_type: str,
        *,
        actor: CurrentUser | None,
        owner_user_id: int | None = None,
        title: str,
        message: str,
        level: str | None = None,
    ) -> None:
        from agent_eval.services.notifications.emitter import emit_notification_event

        try:
            await emit_notification_event(
                event_type,
                project_id=approval.target_project_id or approval.source_project_id,
                domain_id=approval.target_domain_id or approval.source_domain_id,
                actor=actor,
                owner_user_id=owner_user_id,
                resource_type="approval_request",
                resource_id=int(approval.id),
                title=title,
                message=message,
                level=level,
                payload={
                    "approval_id": int(approval.id),
                    "kind": approval.kind,
                    "status": approval.status,
                    "resource_type": approval.resource_type,
                    "resource_id": approval.resource_id,
                    "deep_link": f"/approvals?id={int(approval.id)}",
                },
            )
        except Exception:  # pragma: no cover - 通知永不阻断主流程
            logger.exception("审批通知埋点异常（已忽略）")

    # ------------------------------------------------------------------ #
    # 提交
    # ------------------------------------------------------------------ #
    async def submit(
        self,
        *,
        kind: str,
        payload: dict[str, Any],
        user: CurrentUser,
        project: ProjectInfo | None = None,
        db: AsyncSession | None = None,
    ) -> list[ApprovalRequest]:
        if kind not in {item.value for item in ApprovalKind}:
            raise ValidationError(f"未知审批类型: {kind}")
        handler = handler_for(kind)
        async with (open_bypass_session() if db is None else _null_ctx(db)) as session:
            submit_existing = getattr(handler, "submit_existing", None)
            if submit_existing is not None:
                rows = await submit_existing(
                    session, kind=kind, payload=payload, user=user, project=project
                )
                for row in rows or []:
                    await self._notify_submitted(row, user)
                return list(rows or [])
            drafts = await handler.prepare(
                session, kind=kind, payload=payload, user=user, project=project
            )
            created: list[ApprovalRequest] = []
            for draft in drafts:
                existing_id = None
                if draft.dedupe_key:
                    existing_id = await session.scalar(
                        select(ApprovalRequest.id).where(
                            ApprovalRequest.status == ApprovalStatus.PENDING.value,
                            ApprovalRequest.dedupe_key == draft.dedupe_key,
                        )
                    )
                    if existing_id is not None:
                        raise ConflictError(
                            f"已有在途审批单 #{int(existing_id)}，请勿重复提交"
                        )
                expires_at = None
                days = (
                    int(settings.approval_ttl_days)
                    if draft.expires_in_days is None
                    else int(draft.expires_in_days)
                )
                if kind not in _NO_EXPIRY_KINDS and days > 0:
                    expires_at = now() + timedelta(days=days)
                row = ApprovalRequest(
                    kind=draft.kind,
                    category=draft.category or _CATEGORY_BY_KIND[draft.kind],
                    status=draft.status or ApprovalStatus.PENDING.value,
                    target_scope=draft.target_scope,
                    source_domain_id=draft.source_domain_id,
                    source_project_id=draft.source_project_id,
                    target_domain_id=draft.target_domain_id,
                    target_project_id=draft.target_project_id,
                    resource_type=draft.resource_type,
                    resource_id=draft.resource_id,
                    resource_code=draft.resource_code,
                    source_version=draft.source_version,
                    source_updated_at=draft.source_updated_at,
                    source_hash=draft.source_hash,
                    title=draft.title[:255],
                    summary=(draft.summary or "")[:4000] or None,
                    submit_note=draft.submit_note,
                    detail_json=redact_payload(draft.detail_json or {}),
                    requested_by_id=user.id,
                    requested_by_name=user.username,
                    expires_at=expires_at,
                    dedupe_key=draft.dedupe_key,
                )
                session.add(row)
                try:
                    await session.flush()
                except IntegrityError as exc:
                    await session.rollback()
                    existing = await session.scalar(
                        select(ApprovalRequest.id).where(
                            ApprovalRequest.status == ApprovalStatus.PENDING.value,
                            ApprovalRequest.dedupe_key == draft.dedupe_key,
                        )
                    )
                    raise ConflictError(
                        f"已有在途审批单 #{int(existing)}，请勿重复提交"
                        if existing is not None
                        else "审批单重复提交"
                    ) from exc
                await self._audit(
                    session,
                    row,
                    user,
                    "approval.submitted",
                    detail={"kind": row.kind, "status": row.status},
                )
                created.append(row)
            await session.commit()
            for row in created:
                await session.refresh(row)
                await self._notify_submitted(row, user)
            return created

    async def _notify_submitted(
        self, approval: ApprovalRequest, user: CurrentUser
    ) -> None:
        if approval.status != ApprovalStatus.PENDING.value:
            return
        event_type = _SUBMITTED_EVENT_BY_KIND.get(str(approval.kind))
        if event_type is None:
            return
        await self._emit(
            approval,
            event_type,
            actor=user,
            title=approval.title,
            message=approval.summary or approval.title,
        )

    # ------------------------------------------------------------------ #
    # 查询
    # ------------------------------------------------------------------ #
    async def _incoming_rows(
        self, db: AsyncSession, user: CurrentUser, *, limit: int = 500
    ) -> list[ApprovalRequest]:
        rows = (
            await db.execute(
                select(ApprovalRequest)
                .where(
                    ApprovalRequest.status == ApprovalStatus.PENDING.value,
                    ApprovalRequest.requested_by_id != user.id,
                )
                .order_by(ApprovalRequest.created_at.desc(), ApprovalRequest.id.desc())
                .limit(limit)
            )
        ).scalars().all()
        result: list[ApprovalRequest] = []
        for row in rows:
            if await self.can_review(db, row, user):
                result.append(row)
        return result

    async def list_approvals(
        self,
        *,
        user: CurrentUser,
        box: str = "incoming",
        category: str | None = None,
        kind: str | None = None,
        status: str | None = None,
        domain_id: int | None = None,
        project_id: int | None = None,
        keyword: str | None = None,
        page: int = 1,
        page_size: int = 20,
        db: AsyncSession | None = None,
    ) -> dict[str, Any]:
        async with (open_bypass_session() if db is None else _null_ctx(db)) as session:
            if box == "incoming":
                candidates = await self._incoming_rows(session, user)
                conditions = [ApprovalRequest.id.in_([int(item.id) for item in candidates])]
            elif box == "outgoing":
                conditions = [ApprovalRequest.requested_by_id == user.id]
            else:  # history
                conditions = [
                    or_(
                        ApprovalRequest.requested_by_id == user.id,
                        ApprovalRequest.reviewer_id == user.id,
                    ),
                    ~ApprovalRequest.status.in_(
                        [ApprovalStatus.PENDING.value, ApprovalStatus.STALE.value]
                    ),
                ]
            if category:
                conditions.append(ApprovalRequest.category == category)
            if kind:
                conditions.append(ApprovalRequest.kind == kind)
            if status:
                conditions.append(ApprovalRequest.status == status)
            if domain_id is not None:
                conditions.append(
                    or_(
                        ApprovalRequest.target_domain_id == int(domain_id),
                        ApprovalRequest.source_domain_id == int(domain_id),
                    )
                )
            if project_id is not None:
                conditions.append(
                    or_(
                        ApprovalRequest.target_project_id == int(project_id),
                        ApprovalRequest.source_project_id == int(project_id),
                    )
                )
            if keyword:
                like = f"%{keyword.strip()}%"
                conditions.append(
                    or_(
                        ApprovalRequest.title.ilike(like),
                        ApprovalRequest.resource_code.ilike(like),
                        ApprovalRequest.requested_by_name.ilike(like),
                    )
                )
            total = int(
                (
                    await session.execute(
                        select(func.count())
                        .select_from(ApprovalRequest)
                        .where(*conditions)
                    )
                ).scalar_one()
            )
            rows = (
                await session.execute(
                    select(ApprovalRequest)
                    .where(*conditions)
                    .order_by(
                        ApprovalRequest.created_at.desc(), ApprovalRequest.id.desc()
                    )
                    .offset((page - 1) * page_size)
                    .limit(page_size)
                )
            ).scalars().all()
            items = [
                await self._serialize(session, row, user) for row in rows
            ]
            return {
                "items": items,
                "total": total,
                "page": page,
                "page_size": page_size,
            }

    async def get_summary(
        self, *, user: CurrentUser, db: AsyncSession | None = None
    ) -> dict[str, Any]:
        async with (open_bypass_session() if db is None else _null_ctx(db)) as session:
            incoming = await self._incoming_rows(session, user)
            outgoing_pending = int(
                (
                    await session.execute(
                        select(func.count())
                        .select_from(ApprovalRequest)
                        .where(
                            ApprovalRequest.requested_by_id == user.id,
                            ApprovalRequest.status == ApprovalStatus.PENDING.value,
                        )
                    )
                ).scalar_one()
            )
            by_category: dict[str, int] = {}
            by_kind: dict[str, int] = {}
            for row in incoming:
                by_category[str(row.category)] = by_category.get(str(row.category), 0) + 1
                by_kind[str(row.kind)] = by_kind.get(str(row.kind), 0) + 1
            return {
                "incoming_total": len(incoming),
                "outgoing_pending": outgoing_pending,
                "by_category": by_category,
                "by_kind": by_kind,
            }

    async def get_pending_map(
        self,
        *,
        user: CurrentUser,
        resource_type: str,
        resource_ids: list[int],
        db: AsyncSession | None = None,
    ) -> dict[int, dict[str, Any]]:
        wanted = [int(item) for item in resource_ids if isinstance(item, int)]
        if not wanted:
            return {}
        async with (open_bypass_session() if db is None else _null_ctx(db)) as session:
            rows = (
                await session.execute(
                    select(ApprovalRequest).where(
                        ApprovalRequest.status == ApprovalStatus.PENDING.value,
                        ApprovalRequest.resource_type == resource_type,
                        ApprovalRequest.resource_id.in_(wanted),
                    )
                )
            ).scalars().all()
            return {
                int(row.resource_id): {
                    "id": int(row.id),
                    "kind": row.kind,
                    "status": row.status,
                    "title": row.title,
                }
                for row in rows
                if row.resource_id is not None
            }

    async def get_detail(
        self,
        approval_id: int,
        *,
        user: CurrentUser,
        db: AsyncSession | None = None,
    ) -> dict[str, Any]:
        async with (open_bypass_session() if db is None else _null_ctx(db)) as session:
            row = await self._load(session, approval_id)
            if not await self._can_view(session, row, user):
                raise ForbiddenError("无权查看该审批单")
            payload = await self._serialize(session, row, user, include_detail=True)
            timeline = (
                await session.execute(
                    select(SysAuditLog)
                    .where(
                        SysAuditLog.resource == "approval_request",
                        SysAuditLog.resource_id == str(int(row.id)),
                    )
                    .order_by(SysAuditLog.created_at.asc(), SysAuditLog.id.asc())
                )
            ).scalars().all()
            payload["timeline"] = [
                {
                    "action": item.action,
                    "actor": item.actor_username,
                    "detail": redact_payload(item.detail or {}),
                    "created_at": item.created_at,
                    "success": item.success,
                }
                for item in timeline
            ]
            return payload

    async def _can_view(
        self, db: AsyncSession, row: ApprovalRequest, user: CurrentUser
    ) -> bool:
        if is_platform_admin(user):
            return True
        if row.requested_by_id is not None and int(row.requested_by_id) == int(user.id):
            return True
        if row.reviewer_id is not None and int(row.reviewer_id) == int(user.id):
            return True
        return await self.can_review(db, row, user)

    async def _serialize(
        self,
        db: AsyncSession,
        row: ApprovalRequest,
        user: CurrentUser,
        *,
        include_detail: bool = False,
    ) -> dict[str, Any]:
        can_review = await self.can_review(db, row, user)
        is_requester = row.requested_by_id is not None and int(row.requested_by_id) == int(user.id)
        actions: list[str] = []
        if row.status == ApprovalStatus.PENDING.value and can_review:
            actions.extend(["approve", "reject"])
            if row.kind in (
                ApprovalKind.CASE_PROMOTION.value,
                ApprovalKind.CASE_TRANSFER.value,
                ApprovalKind.ASSET_PUBLISH.value,
            ):
                actions.append("request_changes")
        if (
            is_requester
            and row.status in APPROVAL_WITHDRAWABLE_STATUSES
        ):
            actions.append("withdraw")
        if (
            is_requester
            and row.status in APPROVAL_RESUBMITTABLE_STATUSES
        ):
            actions.append("resubmit")
        payload: dict[str, Any] = {
            "id": int(row.id),
            "kind": row.kind,
            "category": row.category,
            "status": row.status,
            "target_scope": row.target_scope,
            "source_domain_id": row.source_domain_id,
            "source_project_id": row.source_project_id,
            "target_domain_id": row.target_domain_id,
            "target_project_id": row.target_project_id,
            "resource_type": row.resource_type,
            "resource_id": row.resource_id,
            "resource_code": row.resource_code,
            "result_resource_id": row.result_resource_id,
            "source_version": row.source_version,
            "title": row.title,
            "summary": row.summary,
            "submit_note": row.submit_note,
            "requested_by_id": row.requested_by_id,
            "requested_by_name": row.requested_by_name,
            "reviewer_id": row.reviewer_id,
            "reviewer_name": row.reviewer_name,
            "review_comment": row.review_comment,
            "reviewed_at": row.reviewed_at,
            "expires_at": row.expires_at,
            "last_error": row.last_error,
            "created_at": row.created_at,
            "updated_at": row.updated_at,
            "deep_link": f"/approvals?id={int(row.id)}",
            "actions": actions,
        }
        if include_detail:
            payload["detail_json"] = redact_payload(row.detail_json or {})
            if row.category == ApprovalCategory.CASE.value:
                payload["gate_report"] = row.gate_report
                payload["source_snapshot"] = row.source_snapshot
                payload["evidence_snapshot"] = row.evidence_snapshot
        return payload

    async def get_evidence_trace(
        self,
        approval_id: int,
        *,
        user: CurrentUser,
        db: AsyncSession | None = None,
    ) -> dict[str, Any]:
        from agent_eval.services.case_flow import service as case_flow_service

        async with (open_bypass_session() if db is None else _null_ctx(db)) as session:
            row = await self._load(session, approval_id)
            if row.category != ApprovalCategory.CASE.value:
                raise ValidationError("仅用例流转审批单附带执行证据")
            if not await self._can_view(session, row, user):
                raise ForbiddenError("无权查看该审批单")
        project_id = int(row.target_project_id or row.source_project_id or 0)
        trace = await case_flow_service.get_promotion_evidence_trace(
            int(row.id), project_id=project_id, operator=user
        )
        return trace.model_dump()

    # ------------------------------------------------------------------ #
    # 决策
    # ------------------------------------------------------------------ #
    async def approve(
        self,
        approval_id: int,
        *,
        user: CurrentUser,
        action: ReviewAction | None = None,
        db: AsyncSession | None = None,
    ) -> dict[str, Any]:
        action = action or ReviewAction()
        async with (open_bypass_session() if db is None else _null_ctx(db)) as session:
            row = await self._load(session, approval_id)
            # CASE_* 的执行器复用既有领域服务（自带行锁与独立事务），此处不能提前锁行，
            # 否则同一条审批记录会在两个连接上互相等待。
            if row.category != ApprovalCategory.CASE.value:
                row = await self._load(session, approval_id, for_update=True)
            self._assert_pending(row)
            await self._assert_reviewer(
                session, row, user, break_glass=bool(action.break_glass)
            )
            handler = handler_for(str(row.kind))
            if await handler.stale(session, row):
                row.status = ApprovalStatus.STALE.value
                await self._audit(
                    session,
                    row,
                    user,
                    "approval.stale",
                    detail={"kind": row.kind, "approval_id": int(row.id)},
                )
                await session.commit()
                raise ConflictError("源资产版本或摘要已漂移，审批单已置为 STALE") from None

            project = await self._project_for_context(session, row)
            info = _project_info(project) if project is not None else None
            is_case = row.category == ApprovalCategory.CASE.value
            if not is_case:
                try:
                    with _project_scope_ctx(info):
                        result = await handler.execute(
                            session, row, reviewer=user, action=action
                        )
                except AppError as exc:
                    await self._record_execute_failure(session, int(row.id), exc)
                    raise
                except Exception as exc:
                    await self._record_execute_failure(session, int(row.id), exc)
                    raise AppError(
                        "审批执行失败，审批单保持待处理", code="APPROVAL_EXECUTE_FAILED"
                    ) from exc
            else:
                try:
                    with _project_scope_ctx(info):
                        result = await handler.execute(
                            session, row, reviewer=user, action=action
                        )
                except AppError:
                    raise
            await session.refresh(row)
            row.status = ApprovalStatus.APPROVED.value
            row.reviewer_id = user.id
            row.reviewer_name = user.username
            row.review_comment = action.comment
            row.reviewed_at = now()
            row.last_error = None
            if result is not None:
                row.result_resource_id = int(result)
            await self._audit(
                session,
                row,
                user,
                "approval.approved",
                detail={
                    "kind": row.kind,
                    "approval_id": int(row.id),
                    "break_glass": bool(action.break_glass),
                    "result_resource_id": row.result_resource_id,
                },
            )
            await session.commit()
            await session.refresh(row)
            await self._notify_decided(row, user, "approved")
            return await self._serialize(session, row, user, include_detail=True)

    async def _record_execute_failure(
        self, session: AsyncSession, approval_id: int, exc: Exception
    ) -> None:
        await session.rollback()
        row = await session.get(ApprovalRequest, approval_id)
        if row is None:
            return
        message = str(getattr(exc, "message", "") or exc)[:500]
        row.last_error = message
        await self._audit(
            session,
            row,
            None,
            "approval.execute_failed",
            detail={"approval_id": approval_id, "error": message},
            success=False,
        )
        await session.commit()

    def _assert_pending(self, row: ApprovalRequest) -> None:
        if row.status == ApprovalStatus.PENDING.value:
            return
        if row.status == ApprovalStatus.EXPIRED.value:
            raise ConflictError("审批单已过期", )
        raise ConflictError("审批单已处理，不能重复决策")

    async def reject(
        self,
        approval_id: int,
        *,
        user: CurrentUser,
        comment: str | None,
        db: AsyncSession | None = None,
    ) -> dict[str, Any]:
        if not (comment or "").strip():
            raise ValidationError("拒绝必须填写原因")
        async with (open_bypass_session() if db is None else _null_ctx(db)) as session:
            row = await self._load(session, approval_id, for_update=True)
            self._assert_pending(row)
            await self._assert_reviewer(session, row, user)
            handler = handler_for(str(row.kind))
            on_reject = getattr(handler, "on_reject", None)
            if on_reject is not None:
                await on_reject(session, row, reviewer=user)
            row.status = ApprovalStatus.REJECTED.value
            row.reviewer_id = user.id
            row.reviewer_name = user.username
            row.review_comment = comment
            row.reviewed_at = now()
            await self._audit(
                session,
                row,
                user,
                "approval.rejected",
                detail={"kind": row.kind, "approval_id": int(row.id), "comment": comment},
            )
            await session.commit()
            await session.refresh(row)
            await self._notify_decided(row, user, "rejected")
            return await self._serialize(session, row, user, include_detail=True)

    async def request_changes(
        self,
        approval_id: int,
        *,
        user: CurrentUser,
        comment: str | None,
        db: AsyncSession | None = None,
    ) -> dict[str, Any]:
        if not (comment or "").strip():
            raise ValidationError("退回修改必须填写意见")
        async with (open_bypass_session() if db is None else _null_ctx(db)) as session:
            row = await self._load(session, approval_id, for_update=True)
            self._assert_pending(row)
            if row.kind not in (
                ApprovalKind.CASE_PROMOTION.value,
                ApprovalKind.CASE_TRANSFER.value,
                ApprovalKind.ASSET_PUBLISH.value,
            ):
                raise ValidationError("该审批类型不支持退回修改")
            await self._assert_reviewer(session, row, user)
            row.status = ApprovalStatus.CHANGES_REQUESTED.value
            row.reviewer_id = user.id
            row.reviewer_name = user.username
            row.review_comment = comment
            row.reviewed_at = now()
            await self._audit(
                session,
                row,
                user,
                "approval.changes_requested",
                detail={"kind": row.kind, "approval_id": int(row.id), "comment": comment},
            )
            await session.commit()
            await session.refresh(row)
            await self._notify_decided(row, user, "changes_requested")
            return await self._serialize(session, row, user, include_detail=True)

    async def withdraw(
        self,
        approval_id: int,
        *,
        user: CurrentUser,
        comment: str | None = None,
        db: AsyncSession | None = None,
    ) -> dict[str, Any]:
        async with (open_bypass_session() if db is None else _null_ctx(db)) as session:
            row = await self._load(session, approval_id, for_update=True)
            if row.status not in APPROVAL_WITHDRAWABLE_STATUSES:
                raise ConflictError("当前状态不允许撤回")
            if (
                row.requested_by_id is None
                or int(row.requested_by_id) != int(user.id)
            ) and not is_platform_admin(user):
                raise ForbiddenError("仅申请人可以撤回该审批单")
            row.status = ApprovalStatus.WITHDRAWN.value
            row.review_comment = comment or "申请人撤回"
            await self._audit(
                session,
                row,
                user,
                "approval.withdrawn",
                detail={"kind": row.kind, "approval_id": int(row.id)},
            )
            await session.commit()
            await session.refresh(row)
            await self._emit(
                row,
                "approval.withdrawn",
                actor=user,
                title="审批申请已撤回",
                message=f"{user.username} 撤回了审批单 #{int(row.id)}",
                level="warning",
            )
            return await self._serialize(session, row, user, include_detail=True)

    async def resubmit(
        self,
        approval_id: int,
        *,
        user: CurrentUser,
        comment: str | None = None,
        db: AsyncSession | None = None,
    ) -> dict[str, Any]:
        async with (open_bypass_session() if db is None else _null_ctx(db)) as session:
            row = await self._load(session, approval_id, for_update=True)
            if row.status not in APPROVAL_RESUBMITTABLE_STATUSES:
                raise ConflictError("仅退回修改或 STALE 的审批单可以重新提交")
            if (
                row.requested_by_id is None
                or int(row.requested_by_id) != int(user.id)
            ) and not is_platform_admin(user):
                raise ForbiddenError("仅申请人可以重新提交")
            if row.dedupe_key:
                existing = await session.scalar(
                    select(ApprovalRequest.id).where(
                        ApprovalRequest.id != int(row.id),
                        ApprovalRequest.status == ApprovalStatus.PENDING.value,
                        ApprovalRequest.dedupe_key == row.dedupe_key,
                    )
                )
                if existing is not None:
                    raise ConflictError(
                        f"已有在途审批单 #{int(existing)}，请勿重复提交"
                    )
            row.status = ApprovalStatus.PENDING.value
            row.reviewer_id = None
            row.reviewer_name = None
            row.review_comment = None
            row.reviewed_at = None
            row.last_error = None
            if row.kind not in _NO_EXPIRY_KINDS:
                row.expires_at = now() + timedelta(days=int(settings.approval_ttl_days))
            await self._audit(
                session,
                row,
                user,
                "approval.resubmitted",
                detail={"kind": row.kind, "approval_id": int(row.id), "comment": comment},
            )
            await session.commit()
            await session.refresh(row)
            await self._notify_submitted(row, user)
            return await self._serialize(session, row, user, include_detail=True)

    async def expire_overdue(self, *, limit: int = 200) -> int:
        """定时过期扫描：``PENDING`` 且 ``expires_at <= now()`` → ``EXPIRED``。"""
        async with open_bypass_session() as session:
            rows = (
                await session.execute(
                    select(ApprovalRequest)
                    .where(
                        ApprovalRequest.status == ApprovalStatus.PENDING.value,
                        ApprovalRequest.expires_at.is_not(None),
                        ApprovalRequest.expires_at <= now(),
                    )
                    .order_by(ApprovalRequest.expires_at.asc())
                    .limit(limit)
                )
            ).scalars().all()
            for row in rows:
                row.status = ApprovalStatus.EXPIRED.value
                await self._audit(
                    session,
                    row,
                    None,
                    "approval.expired",
                    detail={"kind": row.kind, "approval_id": int(row.id)},
                )
            await session.commit()
            for row in rows:
                owner = int(row.requested_by_id) if row.requested_by_id else None
                await self._emit(
                    row,
                    "approval.expired",
                    actor=None,
                    owner_user_id=owner,
                    title="审批申请已过期",
                    message=f"审批单 #{int(row.id)} 已超时自动过期",
                    level="warning",
                )
            return len(rows)

    async def _notify_decided(
        self, row: ApprovalRequest, reviewer: CurrentUser, outcome: str
    ) -> None:
        owner = int(row.requested_by_id) if row.requested_by_id else None
        mapping = {
            "approved": ("approval.approved", "审批已通过", "success"),
            "rejected": ("approval.rejected", "审批被拒绝", "error"),
            "changes_requested": ("approval.changes_requested", "审批退回修改", "warning"),
        }
        event_type, title, level = mapping[outcome]
        await self._emit(
            row,
            event_type,
            actor=reviewer,
            owner_user_id=owner,
            title=title,
            message=f"{reviewer.username} 处理了审批单 #{int(row.id)}：{row.review_comment or title}",
            level=level,
        )


class _null_ctx:
    """把外部传入的 AsyncSession 包装成与 ``async with`` 兼容的上下文。"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def __aenter__(self) -> AsyncSession:
        return self.session

    async def __aexit__(self, *exc: object) -> None:
        return None


__all__ = ["ApprovalService"]
