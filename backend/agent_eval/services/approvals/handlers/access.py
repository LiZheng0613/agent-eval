"""ARCH-009 §5.5：成员入组、角色升级、业务域注册与自助注册账号审批 Handler。"""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.core.audit import write_audit
from agent_eval.core.authz import has_platform_permission, is_platform_admin
from agent_eval.core.context import CurrentUser, ProjectInfo
from agent_eval.core.exceptions import (
    ApprovalSourceStaleError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    ValidationError,
)
from agent_eval.core.project_scope import _role_permissions, compute_project_permissions
from agent_eval.core.rbac_hierarchy import (
    can_manage_domain_member,
    can_manage_project_member,
    domain_role_vector,
    is_domain_role_grantable,
    is_project_role_grantable,
    is_strictly_lower_than,
)
from agent_eval.models.enums import ApprovalKind, UserStatus
from agent_eval.models.user import SysRole, SysUser
from agent_eval.models.workspace import (
    AgentDomain,
    DomainMember,
    Project,
    ProjectMember,
)
from agent_eval.services.approvals.handlers.base import (
    ApprovalDraft,
    ApprovalHandler,
    ReviewAction,
    inactive_scope_reason,
)

_JOIN_PROJECT_KINDS = frozenset(
    {
        ApprovalKind.JOIN_PROJECT.value,
        ApprovalKind.UPGRADE_PROJECT_ROLE.value,
    }
)
_JOIN_DOMAIN_KINDS = frozenset(
    {
        ApprovalKind.JOIN_DOMAIN.value,
        ApprovalKind.UPGRADE_DOMAIN_ROLE.value,
    }
)
_DOMAIN_CODE_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$")


async def _active_role(db: AsyncSession, role_id: int, scope: str) -> SysRole:
    role = await db.get(SysRole, int(role_id))
    if role is None or role.scope != scope or role.status != "ACTIVE":
        raise ValidationError(f"角色不存在、已禁用或不属于 {scope} 作用域")
    return role


async def _assert_project_role_upgrade(
    db: AsyncSession, current_role_id: int, target_role: SysRole
) -> None:
    """防权限回缩：团队角色升级审批必须严格高于当前角色，禁止借升级审批反向降权或平级覆盖。"""
    current_role = await db.get(SysRole, int(current_role_id))
    if current_role is None or current_role.status != "ACTIVE":
        return
    current_perms = await _role_permissions(db, int(current_role.id), str(current_role.code))
    target_perms = await _role_permissions(db, int(target_role.id), str(target_role.code))
    if not (current_perms < target_perms):
        raise ValidationError("角色升级目标必须严格高于当前团队角色，降级或平级调整请通过成员管理操作")


async def _assert_domain_role_upgrade(
    db: AsyncSession, current_role_id: int, target_role: SysRole
) -> None:
    """防权限回缩：项目角色升级审批必须严格高于当前项目角色（含 DEV/QA 派生权限向量）。"""
    current_role = await db.get(SysRole, int(current_role_id))
    if current_role is None or current_role.status != "ACTIVE":
        return
    current_vec = await domain_role_vector(db, current_role)
    target_vec = await domain_role_vector(db, target_role)
    if not is_strictly_lower_than(current_vec, target_vec):
        raise ValidationError("角色升级目标必须严格高于当前项目角色，降级或平级调整请通过成员管理操作")


async def _requester_is_system_admin(db: AsyncSession, approval: Any) -> bool:
    from agent_eval.services.workspaces.onboarding import is_active_system_admin

    requester_id = approval.requested_by_id
    if requester_id is None:
        return False
    return await is_active_system_admin(db, int(requester_id))


async def _member_role_covers(
    db: AsyncSession, current_role_id: int, requested_role: SysRole
) -> bool:
    """当前成员角色的权限是否已覆盖申请角色（覆盖即视为入组意图已满足）。"""
    current = await db.get(SysRole, int(current_role_id))
    if current is None or current.status != "ACTIVE":
        return False
    if int(current.id) == int(requested_role.id):
        return True
    # A-07：DOMAIN 角色必须比较含 DEV:/QA: 派生阶段权限的完整快照；
    # 仅比较直接权限会把 DOMAIN_VIEWER 与 DOMAIN_DEV_LEAD 误判为等价覆盖。
    if str(requested_role.scope or "").upper() == "DOMAIN":
        from agent_eval.services.workspaces.onboarding import (
            domain_role_permission_snapshot,
        )

        current_perms = await domain_role_permission_snapshot(db, current)
        requested_perms = await domain_role_permission_snapshot(db, requested_role)
    else:
        current_perms = await _role_permissions(
            db, int(current.id), str(current.code)
        )
        requested_perms = await _role_permissions(
            db, int(requested_role.id), str(requested_role.code)
        )
    return current_perms >= requested_perms


async def _join_target_stale_reason(db: AsyncSession, approval: Any) -> str | None:
    """D3-02：审批前复核申请人与目标状态；返回需要置为 STALE 的原因（None 表示正常）。

    系统管理员申请人不在此判 STALE（AUDIT-003 允许超管自申自审 + break_glass），
    而是在 execute 中「通过但不写入成员行」，避免产生不可见且不可移除的幽灵成员。
    """
    requester_id = approval.requested_by_id
    if requester_id is None:
        return "申请人信息缺失"
    requester = await db.get(SysUser, int(requester_id))
    if requester is None or str(requester.status).upper() != "ACTIVE":
        return "申请人账号已停用或不存在"
    if approval.target_scope == "PROJECT":
        if approval.target_project_id is None:
            return "目标项目信息缺失"
        project = await db.get(Project, int(approval.target_project_id))
        if project is None or not project.is_active:
            return "目标项目已停用或不存在"
        domain = await db.get(AgentDomain, int(project.domain_id))
        if domain is None or not domain.is_active:
            return "目标项目所属业务域已停用或不存在"
    else:
        if approval.target_domain_id is None:
            return "目标业务域信息缺失"
        domain = await db.get(AgentDomain, int(approval.target_domain_id))
        if domain is None or not domain.is_active:
            return "目标业务域已停用或不存在"
    return None


class AccessHandler(ApprovalHandler):
    kinds = frozenset(
        set(_JOIN_PROJECT_KINDS)
        | set(_JOIN_DOMAIN_KINDS)
        | {ApprovalKind.DOMAIN_REGISTRATION.value, ApprovalKind.USER_REGISTRATION.value}
    )

    async def stale(self, db: AsyncSession, approval: Any) -> bool:
        if str(approval.kind) not in (set(_JOIN_PROJECT_KINDS) | set(_JOIN_DOMAIN_KINDS)):
            return False
        return await _join_target_stale_reason(db, approval) is not None

    async def prepare(
        self,
        db: AsyncSession,
        *,
        kind: str,
        payload: dict[str, Any],
        user: CurrentUser,
        project: ProjectInfo | None,
    ) -> list[ApprovalDraft]:
        if kind in _JOIN_PROJECT_KINDS:
            return await self._prepare_project(db, kind, payload, user, project)
        if kind in _JOIN_DOMAIN_KINDS:
            return await self._prepare_domain(db, kind, payload, user)
        if kind == ApprovalKind.DOMAIN_REGISTRATION.value:
            return await self._prepare_domain_registration(db, payload, user, project)
        if kind == ApprovalKind.USER_REGISTRATION.value:
            return await self._prepare_user_registration(db, payload, user)
        raise ValidationError("不支持的 ACCESS 审批类型")

    async def _prepare_project(
        self,
        db: AsyncSession,
        kind: str,
        payload: dict[str, Any],
        user: CurrentUser,
        project: ProjectInfo | None,
    ) -> list[ApprovalDraft]:
        project_id = payload.get("project_id") or (project.id if project else None)
        if not isinstance(project_id, int):
            raise ValidationError("project_id 必填")
        target = await db.get(Project, project_id)
        if target is None or not target.is_active:
            raise NotFoundError("项目不存在或已停用")
        target_domain = await db.get(AgentDomain, int(target.domain_id))
        if target_domain is None or not target_domain.is_active:
            raise ConflictError("项目所属业务域已停用，不能提交入组或升级申请")
        role_id = payload.get("requested_role_id") or payload.get("role_id")
        if not isinstance(role_id, int):
            raise ValidationError("requested_role_id 必填")
        role = await _active_role(db, role_id, "PROJECT")
        existing_member = await db.scalar(
            select(ProjectMember).where(
                ProjectMember.project_id == target.id,
                ProjectMember.user_id == user.id,
            )
        )
        if kind == ApprovalKind.JOIN_PROJECT.value and existing_member is not None:
            raise ConflictError("你已是该项目成员，请改用角色升级申请")
        if kind == ApprovalKind.UPGRADE_PROJECT_ROLE.value:
            if existing_member is None:
                raise ValidationError("仅项目现有成员可以申请角色升级")
            await _assert_project_role_upgrade(db, int(existing_member.role_id), role)
        detail = {
            "requested_role_id": role.id,
            "requested_role_code": role.code,
            "requested_role_name": role.name,
            "approved_role_id": role.id,
            "approved_role_code": role.code,
        }
        return [
            ApprovalDraft(
                kind=kind,
                category="ACCESS",
                target_scope="PROJECT",
                title=f"{'项目入组' if kind == ApprovalKind.JOIN_PROJECT.value else '项目角色升级'}申请 · {target.name}",
                summary=payload.get("reason")
                or f"{user.username} 申请加入 / 升级项目 {target.code}",
                resource_type="project_member",
                resource_id=None,
                resource_code=target.code,
                source_domain_id=int(target.domain_id),
                source_project_id=int(target.id),
                target_domain_id=int(target.domain_id),
                target_project_id=int(target.id),
                dedupe_key=f"ACCESS:P:{target.id}:U:{user.id}",
                detail_json=detail,
                submit_note=payload.get("reason"),
            )
        ]

    async def _prepare_domain(
        self,
        db: AsyncSession,
        kind: str,
        payload: dict[str, Any],
        user: CurrentUser,
    ) -> list[ApprovalDraft]:
        raw_domains = payload.get("domain_ids") or []
        if payload.get("domain_id") is not None:
            raw_domains = [payload.get("domain_id"), *raw_domains]
        domain_ids = list(dict.fromkeys(int(item) for item in raw_domains if item is not None))
        if not domain_ids:
            raise ValidationError("domain_id 或 domain_ids 必填")
        role_id = payload.get("requested_role_id") or payload.get("role_id")
        if not isinstance(role_id, int):
            raise ValidationError("requested_role_id 必填")
        role = await _active_role(db, role_id, "DOMAIN")
        drafts: list[ApprovalDraft] = []
        for domain_id in domain_ids:
            domain = await db.get(AgentDomain, domain_id)
            if domain is None or not domain.is_active:
                raise NotFoundError(f"业务域 {domain_id} 不存在或已停用")
            existing_member = await db.scalar(
                select(DomainMember).where(
                    DomainMember.domain_id == domain.id,
                    DomainMember.user_id == user.id,
                )
            )
            if kind == ApprovalKind.JOIN_DOMAIN.value and existing_member is not None:
                raise ConflictError(f"你已是业务域 {domain.code} 成员")
            if kind == ApprovalKind.UPGRADE_DOMAIN_ROLE.value:
                if existing_member is None:
                    raise ValidationError(f"仅业务域 {domain.code} 现有成员可以申请角色升级")
                await _assert_domain_role_upgrade(db, int(existing_member.role_id), role)
            drafts.append(
                ApprovalDraft(
                    kind=kind,
                    category="ACCESS",
                    target_scope="DOMAIN",
                    title=(
                        f"{'业务域加入' if kind == ApprovalKind.JOIN_DOMAIN.value else '业务域角色升级'}申请 · {domain.name}"
                    ),
                    summary=payload.get("reason")
                    or f"{user.username} 申请加入 / 升级业务域 {domain.code}",
                    resource_type="domain_member",
                    resource_id=None,
                    resource_code=domain.code,
                    source_domain_id=int(domain.id),
                    target_domain_id=int(domain.id),
                    dedupe_key=f"ACCESS:D:{domain.id}:U:{user.id}",
                    detail_json={
                        "requested_role_id": role.id,
                        "requested_role_code": role.code,
                        "requested_role_name": role.name,
                        "approved_role_id": role.id,
                        "approved_role_code": role.code,
                    },
                    submit_note=payload.get("reason"),
                )
            )
        return drafts

    async def _prepare_domain_registration(
        self,
        db: AsyncSession,
        payload: dict[str, Any],
        user: CurrentUser,
        project: ProjectInfo | None,
    ) -> list[ApprovalDraft]:
        code = str(payload.get("domain_code") or "").strip().lower()
        name = str(payload.get("domain_name") or "").strip()
        if not _DOMAIN_CODE_RE.match(code):
            raise ValidationError(
                "domain_code 必须为 3–64 位小写字母 / 数字 / 短横线，且以字母或数字开头结尾"
            )
        if not name:
            raise ValidationError("domain_name 必填")
        exists = await db.scalar(select(AgentDomain.id).where(AgentDomain.code == code))
        if exists is not None:
            raise ConflictError("业务域编码已存在")
        raw_stages = payload.get("stages")
        if raw_stages is None:
            # API / MCP 未传 stages 时保持向后兼容：默认创建 DEV + QA 两个团队。
            stages = ["DEV", "QA"]
        else:
            # UI 显式传空数组表示“一个团队都没选”，必须拒绝，不能静默补成两个团队。
            stages = []
            for item in raw_stages:
                stage = str(item).upper()
                if stage in {"DEV", "QA"} and stage not in stages:
                    stages.append(stage)
            if not stages:
                raise ValidationError("stages 至少包含 DEV 或 QA")
        return [
            ApprovalDraft(
                kind=ApprovalKind.DOMAIN_REGISTRATION.value,
                category="ACCESS",
                target_scope="PLATFORM",
                title=f"新业务域注册申请 · {name}",
                summary=payload.get("reason") or f"{user.username} 申请注册业务域 {code}",
                resource_type="agent_domain",
                resource_id=None,
                resource_code=code,
                source_domain_id=int(project.domain_id) if project else None,
                source_project_id=int(project.id) if project else None,
                dedupe_key=f"DOMAIN_REG:{code}",
                detail_json={
                    "domain_code": code,
                    "domain_name": name,
                    "description": payload.get("description"),
                    "stages": stages,
                },
                submit_note=payload.get("reason"),
            )
        ]

    async def _prepare_user_registration(
        self,
        db: AsyncSession,
        payload: dict[str, Any],
        user: CurrentUser,
    ) -> list[ApprovalDraft]:
        # ANTI-P1-03：自助注册的激活审批单只能由平台管理员 / 持 user:write 的管理员
        # 发起；普通用户不能替他人生成 ``USER_REGISTRATION`` 审批单来绕过注册审核。
        # 口径与 ``can_review(USER_REGISTRATION)`` / 审批通知权限保持一致。
        if not (is_platform_admin(user) or has_platform_permission(user, "user:write")):
            raise ForbiddenError("仅平台管理员可以发起用户注册审批")
        user_id = payload.get("user_id") or payload.get("resource_id")
        if not isinstance(user_id, int):
            raise ValidationError("user_id 必填")
        target = await db.get(SysUser, user_id)
        if target is None:
            raise NotFoundError("待审批账号不存在")
        if target.status != UserStatus.PENDING.value:
            raise ConflictError("仅待审批账号可以生成注册审批单")
        return [
            ApprovalDraft(
                kind=ApprovalKind.USER_REGISTRATION.value,
                category="ACCESS",
                target_scope="PLATFORM",
                title=f"新用户自助注册待审 · {target.username}",
                summary=f"{target.display_name} 申请启用账号",
                resource_type="sys_user",
                resource_id=int(target.id),
                resource_code=target.username,
                dedupe_key=f"USER_REG:{target.id}",
                detail_json={
                    "username": target.username,
                    "display_name": target.display_name,
                    "email_masked": _mask_contact(target.email),
                    "phone_masked": _mask_contact(target.phone),
                },
            )
        ]

    async def execute(
        self,
        db: AsyncSession,
        approval: Any,
        *,
        reviewer: CurrentUser,
        action: ReviewAction,
    ) -> int | None:
        detail = approval.detail_json if isinstance(approval.detail_json, dict) else {}
        kind = str(approval.kind)
        if kind in (_JOIN_PROJECT_KINDS | _JOIN_DOMAIN_KINDS):
            # A-04：预锁项目/域父行并锁审批行后，实时复核目标租户仍活跃，绝不向停用租户写入成员。
            reason = await inactive_scope_reason(db, approval)
            if reason is not None:
                raise ApprovalSourceStaleError(
                    f"{reason}，审批单已置为 STALE"
                )
        if kind in _JOIN_PROJECT_KINDS:
            role_id = int(action.approved_role_id or detail.get("requested_role_id") or 0)
            if not role_id:
                raise ValidationError("缺少审批角色")
            # P2-07：审批人调整角色时必须校验目标作用域与 ACTIVE 状态
            role = await _active_role(db, role_id, "PROJECT")
            # AUDIT-003：角色层级校验只对平台管理员豁免；break_glass 不是跳过层级校验的开关。
            if not is_platform_admin(reviewer):
                project = await db.get(Project, int(approval.target_project_id))
                if project is None:
                    raise NotFoundError("团队不存在")
                actor_perms, _ = await compute_project_permissions(db, reviewer, project)
                if not await is_project_role_grantable(db, reviewer, actor_perms, role):
                    raise ForbiddenError("审批授予的角色不能超出自身团队权限范围")
                if (
                    kind == ApprovalKind.UPGRADE_PROJECT_ROLE.value
                    and not await can_manage_project_member(
                        db, reviewer, project, int(approval.requested_by_id or 0)
                    )
                ):
                    raise ForbiddenError("只能审批升级权限严格低于自身的团队成员")
            member = await db.scalar(
                select(ProjectMember).where(
                    ProjectMember.project_id == int(approval.target_project_id),
                    ProjectMember.user_id == int(approval.requested_by_id or 0),
                )
            )
            if kind == ApprovalKind.JOIN_PROJECT.value:
                if await _requester_is_system_admin(db, approval):
                    # D3-02：系统管理员已拥有全平台团队权限，通过但不写入成员行——
                    # 否则会产生列表不可见、又不可移除的幽灵 project_member 行。
                    approval.detail_json = {**detail, "auto_completed_by_direct_action": True}
                    write_audit(
                        db,
                        project_id=int(approval.target_project_id),
                        domain_id=int(approval.target_domain_id or 0) or None,
                        user=reviewer,
                        action="access.project_role_approved",
                        resource="approval_request",
                        resource_id=int(approval.id),
                        detail={
                            "approval_id": int(approval.id),
                            "role_id": role_id,
                            "system_admin_no_membership_row": True,
                        },
                    )
                    await db.flush()
                    return None
                if member is not None:
                    # D3-01：直改路径已把用户加为成员（票据未来得及收口）——申请意图已满足，
                    # 视为自动完结而不是留下永久 409 的 PENDING 票据；角色低于申请角色时仍提示改用升级申请。
                    if not await _member_role_covers(db, int(member.role_id), role):
                        raise ConflictError(
                            "用户已是项目成员但当前角色低于申请角色，请改用角色升级申请"
                        )
                    approval.detail_json = {
                        **detail,
                        "approved_role_id": int(member.role_id),
                        "auto_completed_by_direct_action": True,
                    }
                    write_audit(
                        db,
                        project_id=int(approval.target_project_id),
                        domain_id=int(approval.target_domain_id or 0) or None,
                        user=reviewer,
                        action="access.project_role_approved",
                        resource="approval_request",
                        resource_id=int(approval.id),
                        detail={
                            "approval_id": int(approval.id),
                            "role_id": int(member.role_id),
                            "auto_completed_by_direct_action": True,
                        },
                    )
                    await db.flush()
                    return None
                db.add(
                    ProjectMember(
                        project_id=int(approval.target_project_id),
                        user_id=int(approval.requested_by_id or 0),
                        role_id=role_id,
                    )
                )
            else:
                if member is None:
                    raise ConflictError("用户已不在该项目，无法升级")
                await _assert_project_role_upgrade(db, int(member.role_id), role)
                member.role_id = role_id
            # 必须整体替换 dict：就地 update 后再赋同一个对象时，SQLAlchemy 的
            # committed_state 已被一起改写，JSON 列不会标记 dirty，回写会丢失。
            approval.detail_json = {
                **detail,
                "approved_role_id": role.id,
                "approved_role_code": role.code,
                "approved_role_name": role.name,
            }
            write_audit(
                db,
                project_id=int(approval.target_project_id),
                domain_id=int(approval.target_domain_id or 0) or None,
                user=reviewer,
                action="access.project_role_approved",
                resource="approval_request",
                resource_id=int(approval.id),
                detail={"approval_id": int(approval.id), "role_id": role_id},
            )
            await db.flush()
            return None
        if kind in _JOIN_DOMAIN_KINDS:
            role_id = int(action.approved_role_id or detail.get("requested_role_id") or 0)
            if not role_id:
                raise ValidationError("缺少审批角色")
            role = await _active_role(db, role_id, "DOMAIN")
            # AUDIT-003：同 PROJECT 分支，break_glass 不再豁免层级校验。
            if not is_platform_admin(reviewer):
                domain_id = int(approval.target_domain_id)
                if not await is_domain_role_grantable(db, reviewer, domain_id, role):
                    raise ForbiddenError("审批授予的角色不能超出自身项目权限范围")
                if (
                    kind == ApprovalKind.UPGRADE_DOMAIN_ROLE.value
                    and not await can_manage_domain_member(
                        db, reviewer, domain_id, int(approval.requested_by_id or 0)
                    )
                ):
                    raise ForbiddenError("只能审批升级权限严格低于自身的项目成员")
            member = await db.scalar(
                select(DomainMember).where(
                    DomainMember.domain_id == int(approval.target_domain_id),
                    DomainMember.user_id == int(approval.requested_by_id or 0),
                )
            )
            if kind == ApprovalKind.JOIN_DOMAIN.value:
                if await _requester_is_system_admin(db, approval):
                    # D3-02：同 JOIN_PROJECT——系统管理员通过但不写入域成员行
                    approval.detail_json = {**detail, "auto_completed_by_direct_action": True}
                    write_audit(
                        db,
                        project_id=None,
                        domain_id=int(approval.target_domain_id),
                        user=reviewer,
                        action="access.domain_role_approved",
                        resource="approval_request",
                        resource_id=int(approval.id),
                        detail={
                            "approval_id": int(approval.id),
                            "role_id": role_id,
                            "system_admin_no_membership_row": True,
                        },
                    )
                    await db.flush()
                    return None
                if member is not None:
                    # D3-01：同 JOIN_PROJECT——已是成员视为申请已满足，自动完结
                    if not await _member_role_covers(db, int(member.role_id), role):
                        raise ConflictError(
                            "用户已是业务域成员但当前角色低于申请角色，请改用角色升级申请"
                        )
                    approval.detail_json = {
                        **detail,
                        "approved_role_id": int(member.role_id),
                        "auto_completed_by_direct_action": True,
                    }
                    write_audit(
                        db,
                        project_id=None,
                        domain_id=int(approval.target_domain_id),
                        user=reviewer,
                        action="access.domain_role_approved",
                        resource="approval_request",
                        resource_id=int(approval.id),
                        detail={
                            "approval_id": int(approval.id),
                            "role_id": int(member.role_id),
                            "auto_completed_by_direct_action": True,
                        },
                    )
                    await db.flush()
                    return None
                db.add(
                    DomainMember(
                        domain_id=int(approval.target_domain_id),
                        user_id=int(approval.requested_by_id or 0),
                        role_id=role_id,
                    )
                )
            else:
                if member is None:
                    raise ConflictError("用户已不在该业务域，无法升级")
                await _assert_domain_role_upgrade(db, int(member.role_id), role)
                member.role_id = role_id
            # 同 JOIN_PROJECT：JSON 列必须整体替换才能被 SQLAlchemy 标记为脏数据。
            approval.detail_json = {
                **detail,
                "approved_role_id": role.id,
                "approved_role_code": role.code,
                "approved_role_name": role.name,
            }
            write_audit(
                db,
                project_id=None,
                domain_id=int(approval.target_domain_id or 0) or None,
                user=reviewer,
                action="access.domain_role_approved",
                resource="approval_request",
                resource_id=int(approval.id),
                detail={"approval_id": int(approval.id), "role_id": role_id},
            )
            await db.flush()
            return None
        if kind == ApprovalKind.DOMAIN_REGISTRATION.value:
            return await self._create_domain(db, approval, detail, reviewer)
        if kind == ApprovalKind.USER_REGISTRATION.value:
            target = await db.get(SysUser, int(approval.resource_id or 0))
            if target is None:
                raise NotFoundError("待审批账号不存在")
            # AUDIT-013：账号可能已被管理员通过 update_user 直接改为 ACTIVE / DISABLED，
            # 此时在途审批单不得再次改写账号状态。
            if target.status != UserStatus.PENDING.value:
                raise ConflictError("账号已不在待审批状态，不能再执行注册审批")
            target.status = UserStatus.ACTIVE.value
            target.locked_until = None
            target.failed_login_count = 0
            write_audit(
                db,
                project_id=None,
                user=reviewer,
                action="user.registration_approved",
                resource="approval_request",
                resource_id=int(approval.id),
                detail={"approval_id": int(approval.id), "user_id": int(target.id)},
            )
            await db.flush()
            return int(target.id)
        raise ValidationError("不支持的 ACCESS 审批类型")

    async def _create_domain(
        self,
        db: AsyncSession,
        approval: Any,
        detail: dict[str, Any],
        reviewer: CurrentUser,
    ) -> int:
        code = str(detail.get("domain_code") or "").lower()
        name = str(detail.get("domain_name") or code)
        exists = await db.scalar(select(AgentDomain.id).where(AgentDomain.code == code))
        if exists is not None:
            raise ConflictError("业务域编码已存在")
        domain = AgentDomain(
            code=code,
            name=name[:128],
            description=detail.get("description"),
            is_active=True,
        )
        db.add(domain)
        await db.flush()
        role = await db.scalar(
            select(SysRole).where(
                SysRole.code == "DOMAIN_OWNER",
                SysRole.scope == "DOMAIN",
                SysRole.status == "ACTIVE",
            )
        )
        if role is None:
            raise ValidationError("平台缺少可用的 DOMAIN_OWNER 角色，无法完成建域")
        applicant_id = int(approval.requested_by_id or 0)
        if applicant_id:
            db.add(
                DomainMember(
                    domain_id=int(domain.id),
                    user_id=applicant_id,
                    role_id=int(role.id),
                )
            )
        stages = detail.get("stages") or ["DEV", "QA"]
        # 阶段已由 project.stage 单独承载并在 UI 中展示，项目名不再拼接「（DEV）/（QA）」
        # 后缀，避免侧栏切换器出现「问险（DEV）」这类重复信息。
        project_name = name[:128]
        for stage in (str(item).upper() for item in stages):
            if stage not in {"DEV", "QA"}:
                continue
            db.add(
                Project(
                    domain_id=int(domain.id),
                    code=f"{code}-{stage.lower()}",
                    name=project_name,
                    stage=stage,
                    is_active=True,
                )
            )
        write_audit(
            db,
            project_id=None,
            domain_id=int(domain.id),
            user=reviewer,
            action="domain.registration_approved",
            resource="approval_request",
            resource_id=int(approval.id),
            detail={
                "approval_id": int(approval.id),
                "domain_code": code,
                "stages": list(stages),
            },
        )
        await db.flush()
        return int(domain.id)

    async def on_reject(
        self, db: AsyncSession, approval: Any, *, reviewer: CurrentUser
    ) -> None:
        if approval.kind != ApprovalKind.USER_REGISTRATION.value:
            return
        target = await db.get(SysUser, int(approval.resource_id or 0))
        if target is None:
            raise NotFoundError("待审批账号不存在")
        # AUDIT-013：账号已非 PENDING（如被直接激活 / 禁用）时，拒绝操作不得再次改写状态。
        if target.status != UserStatus.PENDING.value:
            raise ConflictError("账号已不在待审批状态，不能再执行注册审批")
        target.status = UserStatus.DISABLED.value
        target.token_version = int(target.token_version or 1) + 1
        write_audit(
            db,
            project_id=None,
            user=reviewer,
            action="user.registration_rejected",
            resource="approval_request",
            resource_id=int(approval.id),
            detail={"approval_id": int(approval.id), "user_id": int(target.id)},
        )
        await db.flush()


def _mask_contact(value: str | None) -> str | None:
    if not value:
        return None
    if "@" in value:
        local, _, domain = value.partition("@")
        return f"{local[:1]}***@{domain}"
    return f"{value[:3]}****{value[-2:]}" if len(value) > 5 else "***"


__all__ = ["AccessHandler"]
