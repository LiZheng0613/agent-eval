"""ARCH-009 统一审批引擎。

唯一审批表 ``approval_request`` · 唯一 8 状态机 · 行锁 / dedupe 幂等 ·
实时三层 RBAC · 防自审 · STALE 漂移 · 完整审计与统一通知。
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

from fastapi import HTTPException
from sqlalchemy import (
    ColumnElement,
    and_,
    cast,
    false,
    func,
    or_,
    select,
    true,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from agent_eval.core.asset_scope import bump_l2_cache_epochs, can_manage_domain_assets
from agent_eval.core.audit import write_audit
from agent_eval.core.authz import has_platform_permission, is_platform_admin
from agent_eval.core.cache import read_cache
from agent_eval.core.config import settings
from agent_eval.core.context import CurrentUser, ProjectInfo, current_project_var
from agent_eval.core.exceptions import (
    AppError,
    ApprovalSourceStaleError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    ValidationError,
)
from agent_eval.core.logging import get_logger
from agent_eval.core.project_scope import (
    assert_token_project_access,
    compute_domain_permissions,
    compute_project_permissions,
    is_token_project_allowed,
)
from agent_eval.core.search import keyword_condition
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
from agent_eval.models.workspace import AgentDomain, DomainMember, Project, ProjectMember
from agent_eval.services.approvals.handlers import handler_for
from agent_eval.services.approvals.handlers.base import (
    ReviewAction,
    inactive_scope_reason,
    redact_payload,
)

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
#: AUDIT-040：审批通过即改变成员角色 / 归属的类型，通过后需刷新鉴权缓存并同步令牌资格
_MEMBERSHIP_APPROVAL_KINDS: frozenset[str] = frozenset(
    {
        ApprovalKind.JOIN_PROJECT.value,
        ApprovalKind.UPGRADE_PROJECT_ROLE.value,
        ApprovalKind.JOIN_DOMAIN.value,
        ApprovalKind.UPGRADE_DOMAIN_ROLE.value,
        ApprovalKind.DOMAIN_REGISTRATION.value,
    }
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
            # R1-A02：加锁加载必须刷新 identity map 中已缓存的旧属性，否则并发事务
            # 已提交的新状态不会覆盖 ORM 对象，会重复执行 Handler / 覆盖终态。
            stmt = stmt.with_for_update().execution_options(populate_existing=True)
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
        domain = await db.get(AgentDomain, int(project.domain_id))
        if domain is None or not domain.is_active:
            return frozenset()
        try:
            perms, _ = await compute_project_permissions(db, user, project)
        except (AppError, HTTPException):
            return frozenset()
        return perms

    # ------------------------------------------------------------------ #
    # 个人令牌的项目约束（MCP-01）
    # ------------------------------------------------------------------ #
    @staticmethod
    def _is_scoped_token(user: CurrentUser) -> bool:
        """受项目锁 / 白名单约束的个人令牌；超管全局令牌与登录态不受限。"""
        return bool(user.is_pat and not user.is_global_admin_token)

    @staticmethod
    def _row_project_id(approval: ApprovalRequest) -> int | None:
        """审批单归属项目：优先目标项目，平台级单据回退到源项目。"""
        if approval.target_project_id is not None:
            return int(approval.target_project_id)
        if approval.source_project_id is not None:
            return int(approval.source_project_id)
        return None

    @staticmethod
    def _project_audit_detail(approval: ApprovalRequest, user: CurrentUser) -> dict[str, Any]:
        """决策审计补充项目维度：请求级绑定项目 + 审批单目标 / 源项目，便于跨项目处置追溯。"""
        return {
            "request_project_id": getattr(user, "project_id", None),
            "target_project_id": approval.target_project_id,
            "source_project_id": approval.source_project_id,
        }

    @staticmethod
    def _is_case_flow_kind(approval: ApprovalRequest) -> bool:
        return str(approval.kind) in {
            ApprovalKind.CASE_PROMOTION.value,
            ApprovalKind.CASE_TRANSFER.value,
        }

    def _requester_case_flow_source_applies(
        self, approval: ApprovalRequest, user: CurrentUser
    ) -> bool:
        """A-05：CASE 流转申请人本人可同时认可 source_project_id 作为令牌归属。"""
        return bool(
            self._is_case_flow_kind(approval)
            and approval.requested_by_id is not None
            and int(approval.requested_by_id) == int(user.id)
            and approval.source_project_id is not None
        )

    def _token_access_projects(
        self,
        approval: ApprovalRequest,
        user: CurrentUser,
        *,
        allow_source_for_requester: bool,
    ) -> list[int]:
        target = self._row_project_id(approval)
        projects: list[int] = []
        if target is not None:
            projects.append(int(target))
        if (
            allow_source_for_requester
            and approval.source_project_id is not None
            and self._requester_case_flow_source_applies(approval, user)
        ):
            source = int(approval.source_project_id)
            if source not in projects:
                projects.append(source)
        return projects

    def _assert_token_project_scope(
        self,
        approval: ApprovalRequest,
        user: CurrentUser,
        *,
        allow_source_for_requester: bool = False,
    ) -> None:
        """令牌处置 / 查看单张审批单前的强校验。

        审批服务运行在 bypass 会话内，PG RLS 不提供项目隔离，因此必须在这里补上：
        1. 审批单归属项目必须落在令牌的项目锁 / 白名单内；
        2. 请求已绑定项目时（``X-Project-Id`` 解析结果），审批单归属项目必须与之一致，
           防止「锁定项目 A 的会话审批项目 B」。

        A-05：查看详情 / 撤回 / 重提时，CASE 流转申请人本人同时认可源项目；
        审批决策（通过 / 拒绝 / 退回）始终严格按目标项目校验。
        """
        if not self._is_scoped_token(user):
            return
        projects = self._token_access_projects(
            approval, user, allow_source_for_requester=allow_source_for_requester
        )
        if not projects:
            return
        target = self._row_project_id(approval)
        allowed = [pid for pid in projects if is_token_project_allowed(user, pid)]
        if not allowed:
            try:
                assert_token_project_access(user, target)
            except HTTPException as exc:
                # 与审批服务其余错误保持同一响应结构（code / message）
                raise ForbiddenError(
                    str(exc.detail), code="APPROVAL_PROJECT_LOCKED"
                ) from exc
            raise ForbiddenError("无权访问该项目的审批单", code="APPROVAL_PROJECT_LOCKED")
        bound = user.project_id
        if bound is not None and all(int(pid) != int(bound) for pid in allowed):
            raise ForbiddenError(
                "当前请求已绑定其他项目，不能处置该项目的审批单",
                code="APPROVAL_PROJECT_LOCKED",
            )

    async def _assert_visible(
        self, db: AsyncSession, row: ApprovalRequest, user: CurrentUser
    ) -> None:
        """R1-A05：单张审批单入口主体可见性 / 令牌项目锁校验（先于状态 / 类型检查）。"""
        if await self._can_view(db, row, user):
            return
        if not self._can_token_access(row, user):
            self._assert_token_project_scope(row, user)
        raise ForbiddenError("无权查看该审批单")

    def _can_token_access(self, approval: ApprovalRequest, user: CurrentUser) -> bool:
        """_assert_token_project_scope 的布尔版本，供列表 / 可见性判断使用（绝不抛异常）。"""
        if not self._is_scoped_token(user):
            return True
        projects = self._token_access_projects(
            approval, user, allow_source_for_requester=True
        )
        if not projects:
            return True
        allowed = [pid for pid in projects if is_token_project_allowed(user, pid)]
        if not allowed:
            return False
        bound = user.project_id
        return bound is None or any(int(pid) == int(bound) for pid in allowed)

    def _token_scope_condition(
        self, user: CurrentUser
    ) -> ColumnElement[bool] | None:
        """审批列表的令牌项目过滤条件；登录态与超管全局令牌返回 ``None``（不过滤）。"""
        if not self._is_scoped_token(user):
            return None
        bound = user.project_id
        if bound is not None:
            project_ids = [int(bound)] if is_token_project_allowed(user, bound) else []
        elif user.allowed_project_ids is not None:
            project_ids = sorted(int(item) for item in user.allowed_project_ids)
        else:
            # 存量未声明白名单的 USER 令牌：跟随本人全部有权项目
            return None
        if not project_ids:
            return false()
        return or_(
            ApprovalRequest.target_project_id.in_(project_ids),
            and_(
                ApprovalRequest.target_project_id.is_(None),
                ApprovalRequest.source_project_id.in_(project_ids),
            ),
            # A-05：申请人本人的跨项目 CASE 流转列表（outgoing）同时认可源项目范围。
            and_(
                ApprovalRequest.requested_by_id == user.id,
                ApprovalRequest.kind.in_(
                    [
                        ApprovalKind.CASE_PROMOTION.value,
                        ApprovalKind.CASE_TRANSFER.value,
                    ]
                ),
                ApprovalRequest.source_project_id.in_(project_ids),
            ),
        )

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
            if approval.target_domain_id is None:
                return False
            domain = await db.get(AgentDomain, int(approval.target_domain_id))
            if domain is None or not domain.is_active:
                return False
            return await can_manage_domain_assets(
                db, user, int(approval.target_domain_id)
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
        # AUDIT-003：break_glass 紧急审批仅限平台管理员，非自审场景同样不得携带。
        if break_glass and not is_platform_admin(user):
            raise ForbiddenError(
                "仅平台管理员可使用 break_glass 紧急审批", code="BREAK_GLASS_FORBIDDEN"
            )
        # MCP-01：审批服务运行在 bypass 会话内，必须在此补上令牌的项目锁 / 白名单 / 请求级绑定校验
        self._assert_token_project_scope(approval, user)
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
            if project_id is None:
                continue
            project = (
                await db.execute(
                    select(Project)
                    .where(Project.id == int(project_id))
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            if project is None or not project.is_active:
                continue
            domain = await db.get(AgentDomain, int(project.domain_id))
            if domain is not None and domain.is_active:
                return project
        domain_id = approval.target_domain_id or approval.source_domain_id
        if domain_id is not None:
            return await db.scalar(
                select(Project)
                .join(AgentDomain, AgentDomain.id == Project.domain_id)
                .where(
                    Project.domain_id == int(domain_id),
                    Project.is_active.is_(True),
                    AgentDomain.is_active.is_(True),
                )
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
        delivery_scope: str | None = None,
        delivery_permission: str | None = None,
        prefer_source_project: bool = False,
    ) -> None:
        from agent_eval.services.notifications.emitter import emit_notification_event

        if prefer_source_project:
            project_id = approval.source_project_id or approval.target_project_id
            domain_id = approval.source_domain_id or approval.target_domain_id
        else:
            project_id = approval.target_project_id or approval.source_project_id
            domain_id = approval.target_domain_id or approval.source_domain_id
        try:
            await emit_notification_event(
                event_type,
                project_id=project_id,
                domain_id=domain_id,
                actor=actor,
                owner_user_id=owner_user_id,
                resource_type="approval_request",
                resource_id=int(approval.id),
                title=title,
                message=message,
                level=level,
                delivery_scope=delivery_scope,
                delivery_permission=delivery_permission,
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
                # A-05：submit_existing 同样校验源项目在令牌项目范围内，
                # 避免越出令牌绑定项目提交后形成不可见 / 不可撤回的审批单。
                if self._is_scoped_token(user):
                    for row in rows or []:
                        source_project_id = (
                            row.source_project_id
                            if row.source_project_id is not None
                            else self._row_project_id(row)
                        )
                        try:
                            assert_token_project_access(user, source_project_id)
                        except HTTPException as exc:
                            raise ForbiddenError(
                                str(exc.detail), code="APPROVAL_PROJECT_LOCKED"
                            ) from exc
                for row in rows or []:
                    await self._notify_submitted(row, user)
                return list(rows or [])
            drafts = await handler.prepare(
                session, kind=kind, payload=payload, user=user, project=project
            )
            # MCP-01：个人令牌提交审批时，源 / 目标项目都必须落在令牌的项目锁 / 白名单内
            if self._is_scoped_token(user):
                for draft in drafts:
                    assert_token_project_access(user, draft.target_project_id)
                    assert_token_project_access(user, draft.source_project_id)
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
    async def _approvable_scope(
        self, db: AsyncSession, user: CurrentUser
    ) -> dict[str, Any] | None:
        """R2-P2-02：一次性计算当前用户可审批的 kind → project_ids / domain_ids。

        返回 ``None`` 表示平台管理员（可审批全部）。权限集合按用户实际成员关系
        逐项目 / 逐域计算一次，随后下推为 SQL 条件，彻底消除逐审批单 N+1。
        """
        if is_platform_admin(user):
            return None
        project_ids: set[int] = set()
        domain_ids: set[int] = set()
        # MCP-01：个人令牌只在其项目锁 / 白名单内、且与请求级绑定项目一致的范围内持有审批资格
        scoped_token = self._is_scoped_token(user)
        token_bound = user.project_id if scoped_token else None
        member_projects = (
            await db.execute(
                select(ProjectMember.project_id).where(
                    ProjectMember.user_id == int(user.id)
                )
            )
        ).scalars().all()
        project_ids.update(int(item) for item in member_projects)
        member_domains = (
            await db.execute(
                select(DomainMember.domain_id).where(
                    DomainMember.user_id == int(user.id)
                )
            )
        ).scalars().all()
        domain_ids.update(int(item) for item in member_domains)
        if user.is_global_admin_token:
            project_ids.update(
                int(item)
                for item in (
                    await db.execute(
                        select(Project.id).where(Project.is_active.is_(True))
                    )
                ).scalars().all()
            )
            domain_ids.update(
                int(item)
                for item in (
                    await db.execute(
                        select(AgentDomain.id).where(AgentDomain.is_active.is_(True))
                    )
                ).scalars().all()
            )
        elif user.is_pat and user.allowed_project_ids:
            project_ids.update(int(item) for item in user.allowed_project_ids)
        if domain_ids:
            project_ids.update(
                int(item)
                for item in (
                    await db.execute(
                        select(Project.id).where(
                            Project.domain_id.in_(domain_ids),
                            Project.is_active.is_(True),
                        )
                    )
                ).scalars().all()
            )

        perms_by_project: dict[int, frozenset[str]] = {}
        projects_by_id: dict[int, Project] = {}
        for project_id in project_ids:
            # MCP-01：白名单外 / 非请求绑定项目不参与审批资格计算（等价于与令牌范围取交集）
            if scoped_token and not (
                is_token_project_allowed(user, int(project_id))
                and (token_bound is None or int(project_id) == int(token_bound))
            ):
                continue
            project = await db.get(Project, int(project_id))
            if project is None or not project.is_active:
                continue
            try:
                perms, _ = await compute_project_permissions(db, user, project)
            except (AppError, HTTPException):
                continue
            perms_by_project[int(project_id)] = perms
            projects_by_id[int(project_id)] = project

        perms_by_domain: dict[int, frozenset[str]] = {}
        for domain_id in domain_ids:
            try:
                perms_by_domain[int(domain_id)] = await compute_domain_permissions(
                    db, user, int(domain_id)
                )
            except (AppError, HTTPException):
                perms_by_domain[int(domain_id)] = frozenset()

        def _projects_with(permission: str) -> set[int]:
            return {
                pid for pid, perms in perms_by_project.items() if permission in perms
            }

        env_projects = _projects_with("env:manage_shared")
        case_projects = _projects_with("case_flow:promote_approve")
        member_projects_manage = _projects_with("project:members:manage")
        if scoped_token:
            # 显式与令牌范围取交集，保证 incoming 列表绝不混入白名单外 / 非绑定项目的待办
            token_scope = {
                pid
                for pid in perms_by_project
                if is_token_project_allowed(user, pid)
                and (token_bound is None or pid == int(token_bound))
            }
            env_projects &= token_scope
            case_projects &= token_scope
            member_projects_manage &= token_scope
        domain_members_manage = {
            did
            for did, perms in perms_by_domain.items()
            if "domain:members:manage" in perms
        }
        asset_domains: set[int] = set()
        # R2-A05：超管全局令牌 ae_adm_ 按 token.scopes 收敛后同样可审批域共享资产；
        # PROJECT / USER 令牌仍禁止（can_manage_domain_assets 对非 GLOBAL 恒 False）。
        if not user.is_pat or user.is_global_admin_token:
            # D3-04：列表与裁决必须共用同一谓词——逐个候选域调用 can_manage_domain_assets
            # （与 can_review 一致），避免「列表展示审批按钮但裁决 403」。
            candidate_domains = {
                did
                for did, perms in perms_by_domain.items()
                if "domain:asset_write" in perms
            }
            qa_perms = {
                "env:manage_shared",
                "capability:write",
                "caliber:write",
            }
            for project_id, perms in perms_by_project.items():
                project = projects_by_id.get(project_id)
                if project is None or str(project.stage or "").upper() != "QA":
                    continue
                if qa_perms.issubset(perms):
                    candidate_domains.add(int(project.domain_id))
            for did in candidate_domains:
                try:
                    if await can_manage_domain_assets(db, user, int(did)):
                        asset_domains.add(int(did))
                except (AppError, HTTPException):
                    continue
        return {
            "asset_domains": asset_domains,
            "env_projects": env_projects,
            "case_projects": case_projects,
            "member_projects": member_projects_manage,
            "domain_members": domain_members_manage,
            "domain_manage": has_platform_permission(user, "domain:manage"),
            "user_write": has_platform_permission(user, "user:write"),
        }

    async def _approvable_where_clause(
        self, db: AsyncSession, user: CurrentUser
    ) -> ColumnElement[bool]:
        scope = await self._approvable_scope(db, user)
        if scope is None:
            return true()
        parts: list[ColumnElement[bool]] = []
        if scope["asset_domains"]:
            parts.append(
                and_(
                    ApprovalRequest.kind == ApprovalKind.ASSET_PUBLISH.value,
                    ApprovalRequest.target_domain_id.in_(
                        sorted(scope["asset_domains"])
                    ),
                )
            )
        if scope["env_projects"]:
            parts.append(
                and_(
                    ApprovalRequest.kind
                    == ApprovalKind.ENV_SHARE_IN_PROJECT.value,
                    ApprovalRequest.target_project_id.in_(
                        sorted(scope["env_projects"])
                    ),
                )
            )
        for kind in (
            ApprovalKind.CASE_PROMOTION.value,
            ApprovalKind.CASE_TRANSFER.value,
        ):
            if scope["case_projects"]:
                parts.append(
                    and_(
                        ApprovalRequest.kind == kind,
                        ApprovalRequest.target_project_id.in_(
                            sorted(scope["case_projects"])
                        ),
                    )
                )
        for kind in (
            ApprovalKind.JOIN_PROJECT.value,
            ApprovalKind.UPGRADE_PROJECT_ROLE.value,
        ):
            if scope["member_projects"]:
                parts.append(
                    and_(
                        ApprovalRequest.kind == kind,
                        ApprovalRequest.target_project_id.in_(
                            sorted(scope["member_projects"])
                        ),
                    )
                )
        for kind in (
            ApprovalKind.JOIN_DOMAIN.value,
            ApprovalKind.UPGRADE_DOMAIN_ROLE.value,
        ):
            if scope["domain_members"]:
                parts.append(
                    and_(
                        ApprovalRequest.kind == kind,
                        ApprovalRequest.target_domain_id.in_(
                            sorted(scope["domain_members"])
                        ),
                    )
                )
        if scope["domain_manage"]:
            parts.append(
                ApprovalRequest.kind == ApprovalKind.DOMAIN_REGISTRATION.value
            )
        if scope["user_write"]:
            parts.append(
                ApprovalRequest.kind == ApprovalKind.USER_REGISTRATION.value
            )
        return or_(*parts) if parts else false()

    @staticmethod
    def _detail_summary_expr() -> ColumnElement[Any]:
        """R2-P2-03：列表只投影前端 badge / 列表渲染所需的脱敏摘要字段。"""
        detail = ApprovalRequest.detail_json

        def text(key: str) -> ColumnElement[str]:
            return detail[key].as_string()

        def integer(key: str) -> ColumnElement[int]:
            return detail[key].as_integer()

        return func.jsonb_build_object(
            "requested_role_id", integer("requested_role_id"),
            "requested_role_code", text("requested_role_code"),
            "requested_role_name", text("requested_role_name"),
            "approved_role_id", integer("approved_role_id"),
            "approved_role_code", text("approved_role_code"),
            "domain_code", text("domain_code"),
            "domain_name", text("domain_name"),
            "description", text("description"),
            "stages", cast(detail["stages"], JSONB),
            "direction", text("direction"),
            "action_type", text("action_type"),
            "overwrite_existing", detail["overwrite_existing"].as_boolean(),
            "target_exists", detail["target_exists"].as_boolean(),
        )

    def _history_base_conditions(
        self, user: CurrentUser
    ) -> list[ColumnElement[bool]]:
        """历史箱口径：我发起或我审批过、且已结束（非在途 / 非过期）。

        列表（``box='history'``）与概览计数共用，避免两处口径漂移；
        令牌项目过滤由调用方追加。
        """
        return [
            or_(
                ApprovalRequest.requested_by_id == int(user.id),
                ApprovalRequest.reviewer_id == int(user.id),
            ),
            ~ApprovalRequest.status.in_(
                [ApprovalStatus.PENDING.value, ApprovalStatus.STALE.value]
            ),
        ]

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
                conditions = [
                    ApprovalRequest.status == ApprovalStatus.PENDING.value,
                    ApprovalRequest.requested_by_id != int(user.id),
                    await self._approvable_where_clause(session, user),
                ]
            elif box == "outgoing":
                conditions = [ApprovalRequest.requested_by_id == user.id]
            else:  # history
                conditions = self._history_base_conditions(user)
            # MCP-01：个人令牌只能看到令牌范围（项目锁 / 白名单 / 请求级绑定项目）内的审批单
            token_scope_sql = self._token_scope_condition(user)
            if token_scope_sql is not None:
                conditions.append(token_scope_sql)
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
                # AUDIT-042：复用统一关键词条件，转义 % / _ 通配符，防止全表匹配。
                keyword_filter = keyword_condition(
                    [
                        ApprovalRequest.title,
                        ApprovalRequest.resource_code,
                        ApprovalRequest.requested_by_name,
                    ],
                    keyword,
                )
                if keyword_filter is not None:
                    conditions.append(keyword_filter)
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
                    .options(defer(ApprovalRequest.detail_json))
                    .add_columns(
                        self._detail_summary_expr().label("detail_summary")
                    )
                    .where(*conditions)
                    .order_by(
                        ApprovalRequest.created_at.desc(), ApprovalRequest.id.desc()
                    )
                    .offset((page - 1) * page_size)
                    .limit(page_size)
                )
            ).all()
            items = [
                await self._serialize(
                    session,
                    row,
                    user,
                    detail_summary=detail_summary,
                    can_review_override=True if box == "incoming" else None,
                )
                for row, detail_summary in rows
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
            approvable = await self._approvable_where_clause(session, user)
            grouped = (
                await session.execute(
                    select(
                        ApprovalRequest.category,
                        ApprovalRequest.kind,
                        func.count().label("total"),
                    )
                    .where(
                        ApprovalRequest.status == ApprovalStatus.PENDING.value,
                        ApprovalRequest.requested_by_id != int(user.id),
                        approvable,
                    )
                    .group_by(ApprovalRequest.category, ApprovalRequest.kind)
                )
            ).all()
            token_scope_sql = self._token_scope_condition(user)
            # R1-A06：outgoing_pending 与 list_approvals(box='outgoing') 共用同一令牌范围条件，
            # 避免锁定项目的 PROJECT 令牌在 summary 中看到范围外出站待办。
            outgoing_conditions: list[ColumnElement[bool]] = [
                ApprovalRequest.requested_by_id == user.id,
                ApprovalRequest.status == ApprovalStatus.PENDING.value,
            ]
            if token_scope_sql is not None:
                outgoing_conditions.append(token_scope_sql)
            outgoing_pending = int(
                (
                    await session.execute(
                        select(func.count())
                        .select_from(ApprovalRequest)
                        .where(*outgoing_conditions)
                    )
                ).scalar_one()
            )
            by_category: dict[str, int] = {}
            by_kind: dict[str, int] = {}
            incoming_total = 0
            for category, kind, total in grouped:
                count = int(total or 0)
                incoming_total += count
                by_category[str(category)] = (
                    by_category.get(str(category), 0) + count
                )
                by_kind[str(kind)] = by_kind.get(str(kind), 0) + count
            # 历史箱无「待办」语义，卡片显示归档总条数，口径与列表保持一致。
            history_conditions = self._history_base_conditions(user)
            if token_scope_sql is not None:
                history_conditions.append(token_scope_sql)
            history_total = int(
                (
                    await session.execute(
                        select(func.count())
                        .select_from(ApprovalRequest)
                        .where(*history_conditions)
                    )
                ).scalar_one()
            )
            return {
                "incoming_total": incoming_total,
                "outgoing_pending": outgoing_pending,
                "history_total": history_total,
                "by_category": by_category,
                "by_kind": by_kind,
            }

    async def get_pending_map(
        self,
        *,
        user: CurrentUser,
        resource_type: str,
        resource_ids: list[int],
        include_actionable: bool = False,
        db: AsyncSession | None = None,
    ) -> dict[int, dict[str, Any]]:
        wanted = [int(item) for item in resource_ids if isinstance(item, int)]
        if not wanted:
            return {}
        statuses = (
            [
                ApprovalStatus.PENDING.value,
                ApprovalStatus.CHANGES_REQUESTED.value,
                ApprovalStatus.STALE.value,
            ]
            if include_actionable
            else [ApprovalStatus.PENDING.value]
        )
        async with (open_bypass_session() if db is None else _null_ctx(db)) as session:
            rows = (
                await session.execute(
                    select(ApprovalRequest)
                    .where(
                        ApprovalRequest.status.in_(statuses),
                        ApprovalRequest.resource_type == resource_type,
                        ApprovalRequest.resource_id.in_(wanted),
                    )
                    .order_by(ApprovalRequest.id.desc())
                )
            ).scalars().all()
            visible: dict[int, dict[str, Any]] = {}
            source_perms_cache: dict[int, frozenset[str]] = {}
            for row in rows:
                if row.resource_id is None or int(row.resource_id) in visible:
                    continue
                can_open = await self._can_view(session, row, user)
                allowed = can_open
                if (
                    not allowed
                    and row.category == ApprovalCategory.CASE.value
                    and row.resource_type == "test_case"
                    and row.source_project_id is not None
                ):
                    sid = int(row.source_project_id)
                    if sid not in source_perms_cache:
                        source_perms_cache[sid] = await self._project_permissions(
                            session, user, sid
                        )
                    allowed = "case:read" in source_perms_cache[sid]
                if not allowed:
                    continue
                visible[int(row.resource_id)] = {
                    "id": int(row.id),
                    "kind": row.kind,
                    "status": row.status,
                    "title": row.title,
                    "requested_by_name": row.requested_by_name,
                    "can_open": can_open,
                }
            return visible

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
                if not self._can_token_access(row, user):
                    # MCP-01：因令牌项目范围被拦截时给出精确错误码，而不是笼统的「无权查看」
                    self._assert_token_project_scope(row, user)
                raise ForbiddenError("无权查看该审批单")
            payload = await self._serialize(session, row, user, include_detail=True)
            if row.category == ApprovalCategory.CASE.value:
                await self._enrich_case_detail(session, row, user, payload)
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

    async def _enrich_case_detail(
        self,
        db: AsyncSession,
        row: ApprovalRequest,
        user: CurrentUser,
        payload: dict[str, Any],
    ) -> None:
        """为 CASE_* 审批详情补充目标对比 Diff、语义变更与 target_case_tier（遵守 QA_GOLDEN 盲测保护）。"""
        from agent_eval.models.test_case import TestCase
        from agent_eval.services.case_flow import service as case_flow_service
        from agent_eval.services.revision.snapshot import diff_snapshots

        target_id = row.target_case_id
        diff: list[dict[str, Any]] = []
        semantic_diff: list[dict[str, Any]] = []
        target_case_tier: str | None = None
        computed_redacted: bool | None = None
        had_diff: bool | None = payload.get("has_diff")
        had_semantic_diff: bool | None = payload.get("has_semantic_diff")
        if target_id is not None:
            target_case = await db.get(TestCase, int(target_id))
            if target_case is not None and target_case.deleted_at is None:
                target_snapshot = await case_flow_service._latest_snapshot(
                    db, target_case
                )
                source_snapshot = row.source_snapshot or {}
                raw_diff = diff_snapshots(target_snapshot, source_snapshot)
                raw_semantic = case_flow_service.semantic_diff_snapshots(
                    target_snapshot, source_snapshot
                )
                had_diff = bool(raw_diff)
                had_semantic_diff = bool(raw_semantic)
                target_case_tier = (
                    str(target_case.case_tier) if target_case.case_tier else None
                )
                can_read_target = is_platform_admin(
                    user
                ) or "case:read" in await self._project_permissions(
                    db, user, int(target_case.project_id)
                )
                if target_case.case_tier == "QA_GOLDEN" and not can_read_target:
                    computed_redacted = True
                else:
                    computed_redacted = False
                    diff = redact_payload(raw_diff)
                    semantic_diff = redact_payload(raw_semantic)
                can_preserve_golden = False
                if target_case.case_tier == "QA_GOLDEN":
                    if is_platform_admin(user):
                        can_preserve_golden = True
                    else:
                        target_perms = await self._project_permissions(
                            db, user, int(target_case.project_id)
                        )
                        can_preserve_golden = "case:tier_golden" in target_perms
                payload["can_preserve_golden"] = can_preserve_golden
        payload["diff"] = diff
        payload["semantic_diff"] = semantic_diff
        payload["target_case_tier"] = target_case_tier
        payload["target_snapshot_redacted"] = (
            computed_redacted
            if computed_redacted is not None
            else bool(payload.get("target_snapshot_redacted"))
        )
        payload["has_diff"] = had_diff
        payload["has_semantic_diff"] = had_semantic_diff

    async def _can_view(
        self, db: AsyncSession, row: ApprovalRequest, user: CurrentUser
    ) -> bool:
        if is_platform_admin(user):
            return True
        # MCP-01：个人令牌（含申请人本人）只能在令牌范围内查看审批单
        if not self._can_token_access(row, user):
            return False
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
        detail_summary: dict[str, Any] | None = None,
        can_review_override: bool | None = None,
    ) -> dict[str, Any]:
        can_review = (
            can_review_override
            if can_review_override is not None
            else await self.can_review(db, row, user)
        )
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
            "detail_summary": detail_summary or {},
        }
        if row.category == ApprovalCategory.CASE.value:
            # 兼容既有用例流转前端 / 测试契约（数据仍只存于 approval_request）。
            # 列表查询已 defer(detail_json)：未加载时只返回列字段，避免同步 lazy load。
            detail_loaded = "detail_json" in row.__dict__
            payload["target_case_id"] = row.result_resource_id
            payload["direction"] = row.direction if detail_loaded else None
            payload["action_type"] = row.action_type if detail_loaded else None
            payload["lineage_key"] = row.lineage_key if detail_loaded else None
            payload["target_snapshot"] = None
            gate_report = row.gate_report if detail_loaded else None

            def _gate_flag(key: str) -> bool:
                for gate in (gate_report or {}).get("gates") or []:
                    details = gate.get("details") or {}
                    if key in details:
                        return bool(details[key])
                return bool((gate_report or {}).get(key))

            payload["target_snapshot_redacted"] = _gate_flag(
                "target_snapshot_redacted"
            )
            payload["has_diff"] = _gate_flag("has_diff")
            payload["has_semantic_diff"] = _gate_flag("has_semantic_diff")
        if include_detail:
            payload["detail_json"] = redact_payload(row.detail_json or {})
            if row.category == ApprovalCategory.CASE.value:
                # P3-01：读路径统一二次脱敏，兼容早期未脱敏的存量行。
                payload["gate_report"] = (
                    redact_payload(row.gate_report)
                    if row.gate_report is not None
                    else None
                )
                payload["source_snapshot"] = redact_payload(
                    row.source_snapshot or {}
                )
                payload["evidence_snapshot"] = (
                    redact_payload(row.evidence_snapshot)
                    if row.evidence_snapshot is not None
                    else None
                )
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
            # R1-A05：先做主体可见性 / 令牌项目范围校验，再校验审批单类型，
            # 避免跨项目探测审批单类型（422 vs 403）或状态（409 vs 403）的 oracle。
            if not await self._can_view(session, row, user):
                if not self._can_token_access(row, user):
                    self._assert_token_project_scope(row, user)
                raise ForbiddenError("无权查看该审批单")
            if row.category != ApprovalCategory.CASE.value:
                raise ValidationError("仅用例流转审批单附带执行证据")
            # AUDIT-060：DEV 提单人只在源项目具备 case:read，审批人只在目标项目具备
            # case:read；按操作者实际可读的项目选择校验上下文，而不是固定目标项目。
            project_id = 0
            for candidate in (row.source_project_id, row.target_project_id):
                if candidate is None:
                    continue
                if await case_flow_service._can_read_project_cases(
                    session, user, int(candidate)
                ):
                    project_id = int(candidate)
                    break
            if not project_id:
                raise ForbiddenError("缺少源项目或目标项目的 case:read 权限")
        trace = await case_flow_service.get_promotion_evidence_trace(
            int(row.id), project_id=project_id, operator=user
        )
        return trace.model_dump()

    # ------------------------------------------------------------------ #
    # 决策
    # ------------------------------------------------------------------ #
    async def _prelock_approval_membership_targets(
        self, session: AsyncSession, row: ApprovalRequest
    ) -> None:
        """R1-04：执行涉及用户 / 成员变更的审批前，先按全局顺序预锁目标行。

        统一顺序：``SysUser (ORDER BY id)`` → ``AgentDomain / Project (ORDER BY id)``
        → 后续 Token / Invite / Approval。避免先锁 ``ApprovalRequest`` 再等待
        ``SysUser`` / 成员父行，与 ``update_user`` / 成员降权形成反向死锁。
        """
        from agent_eval.services.workspaces.onboarding import lock_user_rows_for_update

        kind = str(row.kind)
        user_ids: set[int] = set()
        domain_ids: set[int] = set()
        project_ids: set[int] = set()
        project_kinds = {
            ApprovalKind.JOIN_PROJECT.value,
            ApprovalKind.UPGRADE_PROJECT_ROLE.value,
        }
        domain_kinds = {
            ApprovalKind.JOIN_DOMAIN.value,
            ApprovalKind.UPGRADE_DOMAIN_ROLE.value,
        }
        if (
            kind in project_kinds or kind in domain_kinds
        ) and row.requested_by_id is not None:
            user_ids.add(int(row.requested_by_id))
        if kind in project_kinds:
            if row.target_domain_id is not None:
                domain_ids.add(int(row.target_domain_id))
            if row.target_project_id is not None:
                project_ids.add(int(row.target_project_id))
        elif kind in domain_kinds:
            domain_id = row.target_domain_id or row.source_domain_id
            if domain_id is not None:
                domain_ids.add(int(domain_id))
        elif kind == ApprovalKind.USER_REGISTRATION.value:
            if row.resource_id is not None:
                user_ids.add(int(row.resource_id))
        elif (
            kind == ApprovalKind.DOMAIN_REGISTRATION.value
            and row.requested_by_id is not None
        ):
            user_ids.add(int(row.requested_by_id))

        if user_ids:
            await lock_user_rows_for_update(session, *sorted(user_ids))
        if domain_ids:
            await session.execute(
                select(AgentDomain.id)
                .where(AgentDomain.id.in_(sorted(domain_ids)))
                .order_by(AgentDomain.id.asc())
                .with_for_update()
            )
        if project_ids:
            await session.execute(
                select(Project.id)
                .where(Project.id.in_(sorted(project_ids)))
                .order_by(Project.id.asc())
                .with_for_update()
            )

    async def _prelock_candidate_for_approval(
        self, session: AsyncSession, row: ApprovalRequest
    ) -> int | None:
        """NEW-01：涉及候选的 CASE 审批先按全局锁序预锁候选行，再锁审批行。"""
        from agent_eval.services.case_flow import service as case_flow_service

        return await case_flow_service.prelock_candidate_for_approval(session, row)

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
            if row.category != ApprovalCategory.CASE.value:
                # R1-04：先按全局顺序预锁目标用户 / 作用域父行，再锁审批行。
                await self._prelock_approval_membership_targets(session, row)
                row = await self._load(session, approval_id, for_update=True)
            else:
                # NEW-01：CASE 审批复用当前会话，先预锁关联候选行，再由
                # approve_promotion 锁审批行，保持 候选行 → 审批行 锁序。
                await self._prelock_candidate_for_approval(session, row)
            # R1-A05：先做主体可见性 / 令牌项目锁校验，再校验状态与审批资格，
            # 防止跨项目通过 409/422 探测审批单状态或类型。
            await self._assert_visible(session, row, user)
            self._assert_pending(row)
            await self._assert_reviewer(
                session, row, user, break_glass=bool(action.break_glass)
            )
            handler = handler_for(str(row.kind))
            if await handler.stale(session, row):
                if row.category == ApprovalCategory.CASE.value:
                    # AUDIT-014：CASE_* 的 row 是无锁快照，置 STALE 必须用条件更新
                    # ``WHERE id = :id AND status = 'PENDING'`` 并校验 rowcount，
                    # 不得覆盖并发事务已写入的 APPROVED / WITHDRAWN / REJECTED 终态。
                    await self._mark_case_stale_atomically(session, row)
                else:
                    await self._transition_status(
                        session,
                        row,
                        from_statuses=(ApprovalStatus.PENDING.value,),
                        new_status=ApprovalStatus.STALE.value,
                    )
                await self._audit(
                    session,
                    row,
                    user,
                    "approval.stale",
                    detail={"kind": row.kind, "approval_id": int(row.id)},
                )
                await session.commit()
                # D3-03：STALE 需要申请人采取行动（可重新提交），与退回修改同类必须通知
                await self._notify_decided(row, user, "stale")
                raise ConflictError("源资产版本或摘要已漂移，审批单已置为 STALE") from None

            project = await self._project_for_context(session, row)
            info = _project_info(project) if project is not None else None
            is_case = row.category == ApprovalCategory.CASE.value
            try:
                with _project_scope_ctx(info):
                    result = await handler.execute(
                        session, row, reviewer=user, action=action
                    )
            except ApprovalSourceStaleError as exc:
                # A-03：执行期持锁复核发现源对象漂移：回滚任何未提交副作用，将审批单原子置为 STALE。
                await session.rollback()
                row = await self._load(session, int(approval_id), for_update=True)
                if row.status == ApprovalStatus.PENDING.value:
                    if row.category == ApprovalCategory.CASE.value:
                        await self._mark_case_stale_atomically(session, row)
                    else:
                        await self._transition_status(
                            session,
                            row,
                            from_statuses=(ApprovalStatus.PENDING.value,),
                            new_status=ApprovalStatus.STALE.value,
                        )
                    await self._audit(
                        session,
                        row,
                        user,
                        "approval.stale",
                        detail={
                            "kind": row.kind,
                            "approval_id": int(row.id),
                            "source_drift_on_execute": True,
                        },
                    )
                    await session.commit()
                    await session.refresh(row)
                    await self._notify_decided(row, user, "stale")
                    raise ConflictError(str(exc.message)) from None
                raise ConflictError(str(exc.message)) from None
            except AppError as exc:
                # P2-02：CASE_* 领域服务抛出的 AppError 也必须落 last_error + 审计。
                await self._record_execute_failure(session, int(row.id), exc)
                raise
            except Exception as exc:
                await self._record_execute_failure(session, int(row.id), exc)
                raise AppError(
                    "审批执行失败，审批单保持待处理", code="APPROVAL_EXECUTE_FAILED"
                ) from exc
            await session.refresh(row)
            if is_case:
                # CASE_* 的状态 / reviewer / 审计由 case_flow_service 在同一行上以
                # FOR UPDATE 完成；外层不再重复写状态，避免并发重复通知与覆盖。
                if row.status != ApprovalStatus.APPROVED.value:
                    raise AppError(
                        "用例流转审批未完成，审批单保持待处理",
                        code="APPROVAL_EXECUTE_FAILED",
                    )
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
                        **self._project_audit_detail(row, user),
                    },
                )
                await session.commit()
                await session.refresh(row)
                await self._notify_decided(row, user, "approved")
                return await self._serialize(
                    session, row, user, include_detail=True
                )
            # R1-A02：条件更新 WHERE status='PENDING' 并校验 rowcount，绝不覆盖并发终态。
            await self._transition_status(
                session,
                row,
                from_statuses=(ApprovalStatus.PENDING.value,),
                new_status=ApprovalStatus.APPROVED.value,
                conflict_message="审批单已处理，不能重复决策",
            )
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
                    **self._project_audit_detail(row, user),
                },
            )
            if action.break_glass:
                # AUDIT-060：break_glass 紧急审批写入专项审计 action，便于按 action 检索追溯。
                await self._audit(
                    session,
                    row,
                    user,
                    "approval.break_glass_approved",
                    detail={
                        "kind": row.kind,
                        "approval_id": int(row.id),
                        "break_glass": True,
                        "is_self_approval": bool(
                            row.requested_by_id is not None
                            and int(row.requested_by_id) == int(user.id)
                        ),
                        "comment": (action.comment or "")[:500],
                        "result_resource_id": row.result_resource_id,
                    },
                )
            publish_event_info = getattr(row, "_domain_publish_event_info", None)
            await session.commit()
            await session.refresh(row)
            await self._after_membership_change(session, row)
            await self._after_asset_change(
                row, reviewer=user, publish_event_info=publish_event_info
            )
            await self._notify_decided(row, user, "approved")
            return await self._serialize(session, row, user, include_detail=True)

    async def _after_asset_change(
        self,
        row: ApprovalRequest,
        *,
        reviewer: CurrentUser | None = None,
        publish_event_info: dict[str, Any] | None = None,
    ) -> None:
        """L2 共享资产发布 / 平台提升审批通过后，按目标租户与平台精准失效 L2 缓存，
        并为统一审批通过的 L2 资产发布补发领域通知事件（R1-A36）。"""
        kind = str(row.kind)
        if kind not in (
            ApprovalKind.ASSET_PUBLISH.value,
            ApprovalKind.ASSET_PROMOTE_PLATFORM.value,
        ):
            return
        if kind == ApprovalKind.ASSET_PUBLISH.value and publish_event_info:
            try:
                from agent_eval.services.asset_collaboration import (
                    emit_domain_publish_event,
                )

                await emit_domain_publish_event(publish_event_info, actor=reviewer)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning(
                    "审批通过后补发 L2 资产发布通知失败 approval=%s kind=%s",
                    row.id,
                    row.kind,
                    exc_info=True,
                )
        try:
            await bump_l2_cache_epochs(
                project_id=int(row.source_project_id) if row.source_project_id is not None else None,
                domain_id=int(row.target_domain_id or row.source_domain_id)
                if (row.target_domain_id or row.source_domain_id) is not None
                else None,
                platform=(kind == ApprovalKind.ASSET_PROMOTE_PLATFORM.value),
            )
            if str(row.resource_type) == "model_config":
                from agent_eval.services.llm.registry import invalidate_model_cache

                invalidate_model_cache()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning(
                "审批通过后刷新 L2 资产缓存失败 approval=%s kind=%s",
                row.id,
                row.kind,
                exc_info=True,
            )

    async def _after_membership_change(self, session: AsyncSession, row: ApprovalRequest) -> None:
        """AUDIT-040：成员角色变更审批通过后刷新鉴权缓存并同步令牌资格。

        - ``bump_epoch`` 让新成员 / 新角色立即生效，不再等最长 60s 的缓存 TTL；
        - ``sync_tokens_after_membership_change`` 复核该用户全部未吊销 PAT：以更低角色
          「升级」等导致失去项目令牌资格时同步吊销 / 收敛白名单，与直办路径同口径。

        P2 修复：审批状态已在调用前提交，缓存刷新 / 令牌收敛属于「尽力而为」的副作用；
        这些依赖（Redis / DB）短暂不可用时不得把已成功的审批回报成 500，仅记录告警。
        ``asyncio.CancelledError`` 必须继续向上传播，避免取消被吞掉。
        """
        try:
            await self._refresh_membership_side_effects(session, row)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning(
                "审批通过后刷新成员鉴权缓存失败 approval=%s kind=%s",
                row.id,
                row.kind,
                exc_info=True,
            )

    async def _refresh_membership_side_effects(
        self, session: AsyncSession, row: ApprovalRequest
    ) -> None:
        if str(row.kind) not in _MEMBERSHIP_APPROVAL_KINDS:
            return
        user_id = int(row.requested_by_id or 0)
        if not user_id:
            return
        from agent_eval.services.workspaces.onboarding import (
            sync_tokens_after_membership_change,
        )

        revoked = await sync_tokens_after_membership_change(
            session, user_id, reason=f"approval_{str(row.kind).lower()}"
        )
        if revoked:
            await session.commit()
        await read_cache.bump_epoch("u", user_id)
        if row.target_project_id is not None:
            await read_cache.bump_epoch("p", int(row.target_project_id))
        domain_id = row.target_domain_id
        if domain_id is None and str(row.kind) == ApprovalKind.DOMAIN_REGISTRATION.value:
            domain_id = row.result_resource_id
        if domain_id is not None:
            await read_cache.bump_epoch("d", int(domain_id))
        await read_cache.bump_epoch("overview", "global")

    async def _mark_case_stale_atomically(self, session: AsyncSession, row: ApprovalRequest) -> None:
        """CASE_* 审批单置 STALE：条件更新 + rowcount 校验（AUDIT-014）。

        ``rowcount == 0`` 说明并发事务已把单据推进到其他状态，重新读取后按冲突返回，
        绝不覆盖终态。
        """
        approval_id = int(row.id)
        result = await session.execute(
            update(ApprovalRequest)
            .where(
                ApprovalRequest.id == approval_id,
                ApprovalRequest.status == ApprovalStatus.PENDING.value,
            )
            .values(status=ApprovalStatus.STALE.value)
        )
        if result.rowcount != 1:
            await session.rollback()
            current = await session.get(ApprovalRequest, approval_id)
            current_status = str(current.status) if current is not None else "MISSING"
            if current_status == ApprovalStatus.EXPIRED.value:
                raise ConflictError("审批单已过期")
            raise ConflictError(f"审批单已被并发处理（当前状态 {current_status}），不能再置为 STALE")
        await session.refresh(row)

    async def _record_execute_failure(
        self, session: AsyncSession, approval_id: int, exc: Exception
    ) -> None:
        await session.rollback()
        row = await session.get(ApprovalRequest, approval_id)
        if row is None:
            return
        # ANTI-P2-04：只有仍处于待处理状态的审批单才记录执行失败；已通过 / 拒绝 /
        # 撤回 / 过期的单子不能被一次失败补偿覆盖 last_error。
        if row.status != ApprovalStatus.PENDING.value:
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

    async def _transition_status(
        self,
        session: AsyncSession,
        row: ApprovalRequest,
        *,
        from_statuses: tuple[str, ...] | frozenset[str],
        new_status: str,
        conflict_message: str = "审批单已被并发处理，请刷新后重试",
        extra_values: dict[str, Any] | None = None,
    ) -> None:
        """R1-A02：条件状态迁移 ``WHERE id=? AND status IN (?)`` + rowcount 校验。

        ``rowcount != 1`` 说明并发事务已把单据推进到其他状态：回滚当前事务
        （不保留 Handler 副作用 / 审计），按最新状态返回 409。
        """
        approval_id = int(row.id)
        result = await session.execute(
            update(ApprovalRequest)
            .where(
                ApprovalRequest.id == approval_id,
                ApprovalRequest.status.in_(list(from_statuses)),
            )
            .values(status=new_status, **(extra_values or {}))
            .execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:
            await session.rollback()
            current = await session.get(ApprovalRequest, approval_id)
            current_status = str(current.status) if current is not None else "MISSING"
            if current_status == ApprovalStatus.EXPIRED.value:
                raise ConflictError("审批单已过期")
            raise ConflictError(f"{conflict_message}（当前状态 {current_status}）")
        row.status = new_status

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
        async with (open_bypass_session() if db is None else _null_ctx(db)) as session:
            row = await self._load(session, approval_id)
            if str(row.kind) == ApprovalKind.USER_REGISTRATION.value:
                # R1-04：拒绝注册审批会修改 SysUser，必须先预锁目标用户再锁审批行。
                await self._prelock_approval_membership_targets(session, row)
            # NEW-01：关联候选的 CASE 审批先锁候选行，再锁审批行。
            await self._prelock_candidate_for_approval(session, row)
            row = await self._load(session, approval_id, for_update=True)
            # R1-A05 / R2-D04：先校验主体可见性 / 令牌项目锁，再校验内容、状态与处置资格。
            await self._assert_visible(session, row, user)
            if not (comment or "").strip():
                raise ValidationError("拒绝必须填写原因")
            self._assert_pending(row)
            await self._assert_reviewer(session, row, user)
            handler = handler_for(str(row.kind))
            on_reject = getattr(handler, "on_reject", None)
            if on_reject is not None:
                await on_reject(session, row, reviewer=user)
            await self._transition_status(
                session,
                row,
                from_statuses=(ApprovalStatus.PENDING.value,),
                new_status=ApprovalStatus.REJECTED.value,
                conflict_message="审批单已处理，不能重复决策",
            )
            row.reviewer_id = user.id
            row.reviewer_name = user.username
            row.review_comment = comment
            row.reviewed_at = now()
            await self._audit(
                session,
                row,
                user,
                "approval.rejected",
                detail={
                    "kind": row.kind,
                    "approval_id": int(row.id),
                    "comment": comment,
                    **self._project_audit_detail(row, user),
                },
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
        async with (open_bypass_session() if db is None else _null_ctx(db)) as session:
            row = await self._load(session, approval_id)
            # NEW-01：关联候选的 CASE 审批先锁候选行，再锁审批行。
            await self._prelock_candidate_for_approval(session, row)
            row = await self._load(session, approval_id, for_update=True)
            # R1-A05 / R2-D04：可见性 / 项目锁校验优先于内容、状态与类型校验。
            await self._assert_visible(session, row, user)
            if not (comment or "").strip():
                raise ValidationError("退回修改必须填写意见")
            self._assert_pending(row)
            if row.kind not in (
                ApprovalKind.CASE_PROMOTION.value,
                ApprovalKind.CASE_TRANSFER.value,
                ApprovalKind.ASSET_PUBLISH.value,
            ):
                raise ValidationError("该审批类型不支持退回修改")
            await self._assert_reviewer(session, row, user)
            await self._transition_status(
                session,
                row,
                from_statuses=(ApprovalStatus.PENDING.value,),
                new_status=ApprovalStatus.CHANGES_REQUESTED.value,
                conflict_message="审批单已处理，不能重复决策",
            )
            row.reviewer_id = user.id
            row.reviewer_name = user.username
            row.review_comment = comment
            row.reviewed_at = now()
            await self._audit(
                session,
                row,
                user,
                "approval.changes_requested",
                detail={
                    "kind": row.kind,
                    "approval_id": int(row.id),
                    "comment": comment,
                    **self._project_audit_detail(row, user),
                },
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
            row = await self._load(session, approval_id)
            # NEW-01：关联候选的 CASE 审批先锁候选行，再锁审批行。
            await self._prelock_candidate_for_approval(session, row)
            row = await self._load(session, approval_id, for_update=True)
            # R1-A05：先做令牌项目范围与申请人资格校验，再校验状态。
            # A-05：撤回仅由申请人本人发起，跨项目 CASE 流转同时认可源项目令牌范围。
            self._assert_token_project_scope(
                row, user, allow_source_for_requester=True
            )
            # R1-D02：撤回语义仅限申请人本人（requested_by_id == user.id），
            # 管理员处理他人申请统一走 reject（原因必填），与 _serialize actions / 前端 UI 一致。
            if row.requested_by_id is None or int(row.requested_by_id) != int(user.id):
                raise ForbiddenError("仅申请人可以撤回该审批单")
            if row.status not in APPROVAL_WITHDRAWABLE_STATUSES:
                raise ConflictError("当前状态不允许撤回")
            handler = handler_for(str(row.kind))
            on_withdraw = getattr(handler, "on_withdraw", None)
            if on_withdraw is not None:
                await on_withdraw(session, row, operator=user)
            await self._transition_status(
                session,
                row,
                from_statuses=APPROVAL_WITHDRAWABLE_STATUSES,
                new_status=ApprovalStatus.WITHDRAWN.value,
                conflict_message="当前状态不允许撤回",
            )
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
            # P2-05：撤回通知继承对应提交通知的投递作用域与审批权限，
            # 否则 ASSET / DOMAIN / PLATFORM 审批单会因 project_id=None 无接收人。
            submitted_event = _SUBMITTED_EVENT_BY_KIND.get(str(row.kind))
            delivery_scope = None
            delivery_permission = None
            if submitted_event is not None:
                from agent_eval.services.notifications.catalog import get_event_def

                submitted_def = get_event_def(submitted_event)
                if submitted_def is not None:
                    delivery_scope = submitted_def.scope
                    delivery_permission = submitted_def.required_permission
            await self._emit(
                row,
                "approval.withdrawn",
                actor=user,
                title="审批申请已撤回",
                message=f"{user.username} 撤回了审批单 #{int(row.id)}",
                level="warning",
                delivery_scope=delivery_scope,
                delivery_permission=delivery_permission,
            )
            return await self._serialize(session, row, user, include_detail=True)

    async def _refresh_draft_for_resubmit(
        self, session: AsyncSession, row: ApprovalRequest, user: CurrentUser
    ) -> Any:
        """按 kind 重新执行 Handler 的提交前校验并生成最新快照。"""
        # A-04：停用项目 / 业务域产生的 STALE 审批禁止通过重提复活。
        reason = await inactive_scope_reason(session, row)
        if reason is not None:
            raise ConflictError(f"{reason}，审批单不能重新提交")
        detail = row.detail_json if isinstance(row.detail_json, dict) else {}
        kind = str(row.kind)
        payload: dict[str, Any] | None
        if kind == ApprovalKind.ASSET_PUBLISH.value:
            payload = {
                "resource_type": row.resource_type,
                "resource_id": row.resource_id,
                "overwrite_existing": bool(detail.get("overwrite_existing")),
                # AUDIT-060：重提必须保留变更说明，不能把原 changelog 丢掉。
                "changelog": detail.get("changelog"),
            }
        elif kind == ApprovalKind.ASSET_PROMOTE_PLATFORM.value:
            payload = {
                "resource_type": row.resource_type,
                "resource_id": row.resource_id,
            }
        elif kind == ApprovalKind.ENV_SHARE_IN_PROJECT.value:
            payload = {"env_id": row.resource_id}
        elif kind in (
            ApprovalKind.JOIN_PROJECT.value,
            ApprovalKind.UPGRADE_PROJECT_ROLE.value,
        ):
            payload = {
                "project_id": row.target_project_id,
                "requested_role_id": detail.get("requested_role_id"),
            }
        elif kind in (
            ApprovalKind.JOIN_DOMAIN.value,
            ApprovalKind.UPGRADE_DOMAIN_ROLE.value,
        ):
            payload = {
                "domain_ids": [row.target_domain_id],
                "requested_role_id": detail.get("requested_role_id"),
            }
        elif kind == ApprovalKind.DOMAIN_REGISTRATION.value:
            payload = {
                "domain_code": detail.get("domain_code") or row.resource_code,
                "domain_name": detail.get("domain_name"),
                "description": detail.get("description"),
                "stages": detail.get("stages"),
            }
        elif kind == ApprovalKind.USER_REGISTRATION.value:
            payload = {"user_id": row.resource_id}
        else:
            payload = None

        if payload is not None:
            project = await self._project_for_context(session, row)
            info = _project_info(project) if project is not None else None
            with _project_scope_ctx(info):
                drafts = await handler_for(kind).prepare(
                    session, kind=kind, payload=payload, user=user, project=info
                )
            if not drafts:
                raise ValidationError("源资源已不满足重新提交条件")
            return drafts[0]

        # CASE_*：重新执行五道 / 三道门禁并刷新快照与证据；门禁失败保持原状态。
        if (
            row.resource_id is not None
            or str(row.resource_type) == "case_candidate"
        ) and kind in (
            ApprovalKind.CASE_PROMOTION.value,
            ApprovalKind.CASE_TRANSFER.value,
        ):
            from agent_eval.services.case_flow import service as case_flow_service

            refreshed = await case_flow_service.refresh_case_flow_for_resubmit(
                session, row, user
            )
            updated = dict(detail)
            updated.update(
                {
                    "direction": refreshed["direction"],
                    "action_type": refreshed["action_type"],
                    "lineage_key": refreshed["lineage_key"],
                    "source_candidate_id": refreshed["source_candidate_id"],
                    "source_snapshot": refreshed["source_snapshot"],
                    "gate_report": refreshed["gate_report"],
                    "evidence_snapshot": refreshed["evidence_snapshot"],
                }
            )
            if refreshed.get("source_case_id") is not None:
                row.resource_type = "test_case"
                row.resource_id = int(refreshed["source_case_id"])
            row.resource_code = refreshed.get("resource_code") or row.resource_code
            row.result_resource_id = refreshed["result_resource_id"]
            row.source_version = int(refreshed["source_version"])
            row.source_updated_at = refreshed["source_updated_at"]
            row.source_hash = refreshed["source_hash"]
            row.detail_json = redact_payload(updated)
        return None

    async def resubmit(
        self,
        approval_id: int,
        *,
        user: CurrentUser,
        comment: str | None = None,
        db: AsyncSession | None = None,
    ) -> dict[str, Any]:
        async with (open_bypass_session() if db is None else _null_ctx(db)) as session:
            # R1-06：统一候选 → 审批加锁顺序：先无锁读取审批定位候选，锁候选行后再锁审批行。
            row = await self._load(session, approval_id)
            candidate_id = row.source_candidate_id
            if (
                candidate_id is None
                and str(row.resource_type) == "case_candidate"
                and row.resource_id is not None
            ):
                candidate_id = int(row.resource_id)
            if candidate_id is not None:
                from agent_eval.services.case_flow import service as case_flow_service

                await case_flow_service.lock_candidate_row_for_update(
                    session, int(candidate_id)
                )
            row = await self._load(session, approval_id, for_update=True)
            # R1-A05：先做令牌项目范围与申请人资格校验，再校验状态。
            # A-05：重提仅申请人本人，跨项目 CASE 流转同时认可源项目令牌范围。
            self._assert_token_project_scope(
                row, user, allow_source_for_requester=True
            )
            # R2-D01：与 withdraw 对齐，重提语义仅限申请人本人（requested_by_id == user.id），
            # 管理员处理他人申请统一走 reject / request_changes，与 _serialize / UI 一致。
            if row.requested_by_id is None or int(row.requested_by_id) != int(user.id):
                raise ForbiddenError("仅申请人可以重新提交")
            if row.status not in APPROVAL_RESUBMITTABLE_STATUSES:
                raise ConflictError("仅退回修改或 STALE 的审批单可以重新提交")
            # A-04：停用项目 / 业务域产生的 STALE 审批禁止重提复活。
            inactive_reason = await inactive_scope_reason(session, row)
            if inactive_reason is not None:
                raise ConflictError(f"{inactive_reason}，审批单不能重新提交")
            draft = await self._refresh_draft_for_resubmit(session, row, user)
            new_dedupe = (getattr(draft, "dedupe_key", None) or row.dedupe_key) if draft is not None else row.dedupe_key
            if new_dedupe:
                existing = await session.scalar(
                    select(ApprovalRequest.id).where(
                        ApprovalRequest.id != int(row.id),
                        ApprovalRequest.status == ApprovalStatus.PENDING.value,
                        ApprovalRequest.dedupe_key == new_dedupe,
                    )
                )
                if existing is not None:
                    raise ConflictError(
                        f"已有在途审批单 #{int(existing)}，请勿重复提交"
                    )
            if draft is not None:
                # P1-04：STALE / CHANGES_REQUESTED 重提必须刷新源快照与展示字段，
                # 保留同一 id 与审计时间线。
                row.source_domain_id = draft.source_domain_id
                row.source_project_id = draft.source_project_id
                row.target_domain_id = draft.target_domain_id
                row.target_project_id = draft.target_project_id
                row.resource_type = draft.resource_type
                row.resource_id = draft.resource_id
                row.resource_code = draft.resource_code
                row.source_version = draft.source_version
                row.source_updated_at = draft.source_updated_at
                row.source_hash = draft.source_hash
                row.title = draft.title[:255]
                row.summary = (draft.summary or "")[:4000] or None
                row.submit_note = draft.submit_note or row.submit_note
                row.detail_json = redact_payload(draft.detail_json or {})
            # SR-01：将 dedupe_key 与 status=PENDING 在同一条件 UPDATE 中原子落库，
            # 唯一键冲突（并发重提 / 换键撞在途单）在 try 内捕获并返回 409。
            try:
                await self._transition_status(
                    session,
                    row,
                    from_statuses=APPROVAL_RESUBMITTABLE_STATUSES,
                    new_status=ApprovalStatus.PENDING.value,
                    conflict_message="审批单状态已变更，无法重新提交",
                    extra_values=(
                        {"dedupe_key": draft.dedupe_key} if draft is not None else None
                    ),
                )
            except IntegrityError as exc:
                await session.rollback()
                raise ConflictError("审批单已被并发修改，请刷新后重试") from exc
            if draft is not None:
                row.dedupe_key = draft.dedupe_key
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
            try:
                await session.commit()
            except IntegrityError as exc:
                # AUDIT-060：并发重提撞唯一键时返回 409，而不是 500。
                await session.rollback()
                raise ConflictError("审批单已被并发修改，请刷新后重试") from exc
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
                    .order_by(ApprovalRequest.expires_at.asc(), ApprovalRequest.id.asc())
                    .limit(limit)
                    .with_for_update(skip_locked=True)
                )
            ).scalars().all()
            updated: list[ApprovalRequest] = []
            for row in rows:
                # R2-P2-05：条件更新 + rowcount 校验，避免把并发中刚通过的审批改成过期。
                result = await session.execute(
                    update(ApprovalRequest)
                    .where(
                        ApprovalRequest.id == int(row.id),
                        ApprovalRequest.status == ApprovalStatus.PENDING.value,
                    )
                    .values(status=ApprovalStatus.EXPIRED.value)
                )
                if result.rowcount != 1:
                    continue
                row.status = ApprovalStatus.EXPIRED.value
                updated.append(row)
                await self._audit(
                    session,
                    row,
                    None,
                    "approval.expired",
                    detail={"kind": row.kind, "approval_id": int(row.id)},
                )
            await session.commit()
            for row in updated:
                owner = int(row.requested_by_id) if row.requested_by_id else None
                await self._emit(
                    row,
                    "approval.expired",
                    actor=None,
                    owner_user_id=owner,
                    title="审批申请已过期",
                    message=f"审批单 #{int(row.id)} 已超时自动过期",
                    level="warning",
                    prefer_source_project=True,
                )
            return len(updated)

    async def _notify_decided(
        self, row: ApprovalRequest, reviewer: CurrentUser, outcome: str
    ) -> None:
        owner = int(row.requested_by_id) if row.requested_by_id else None
        mapping = {
            "approved": ("approval.approved", "审批已通过", "success"),
            "rejected": ("approval.rejected", "审批被拒绝", "error"),
            "changes_requested": ("approval.changes_requested", "审批退回修改", "warning"),
            # D3-03：STALE 与 CHANGES_REQUESTED 同类——需要申请人采取行动，必须通知
            "stale": ("approval.stale", "审批单已失效，请重新提交", "warning"),
        }
        event_type, title, level = mapping[outcome]
        actor_name = reviewer.username if reviewer is not None else "system"
        await self._emit(
            row,
            event_type,
            actor=reviewer,
            owner_user_id=owner,
            title=title,
            message=f"{actor_name} 处理了审批单 #{int(row.id)}：{row.review_comment or title}",
            level=level,
            prefer_source_project=True,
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
