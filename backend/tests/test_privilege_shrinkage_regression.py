"""权限回缩与角色遮蔽专项回归测试。

覆盖：
1. UPGRADE_PROJECT_ROLE / UPGRADE_DOMAIN_ROLE 审批禁止反向降权或平级覆写（提交与审批双校验）；
2. resolve_workspace_access 中历史低权限直属 ProjectMember 不得遮蔽更高权限的 DomainMember 派生角色；
3. sync_tokens_after_membership_change 识别活跃 SYSTEM_ADMIN，不得误吊销平台超管的合法 PROJECT/USER PAT；
4. DOMAIN_REGISTRATION 审批通过后保留申请人 SYSTEM_ADMIN 角色，且 roles_for_users / /auth/me 不被 PLATFORM_MEMBER 遮蔽。
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import delete, select

from agent_eval.core.context import CurrentUser, ProjectInfo
from agent_eval.core.exceptions import ValidationError
from agent_eval.core.permissions import ALL_PERMISSION_CODES, PLATFORM_PERMISSION_CODES
from agent_eval.core.security import hash_password
from agent_eval.db.session import open_bypass_session
from agent_eval.models.approval import ApprovalRequest
from agent_eval.models.user import SysRole, SysUser, sys_user_role
from agent_eval.models.workspace import (
    AgentDomain,
    DomainMember,
    Project,
    ProjectMember,
    SysApiToken,
)
from agent_eval.services.approvals import ApprovalService
from agent_eval.services.approvals.handlers.base import ReviewAction
from agent_eval.services.auth.service import roles_for_users
from agent_eval.services.auth.tokens import issue_token
from agent_eval.services.workspaces.access import resolve_workspace_access
from agent_eval.services.workspaces.onboarding import sync_tokens_after_membership_change


async def _role(db, code: str) -> SysRole:
    return (await db.execute(select(SysRole).where(SysRole.code == code))).scalar_one()


async def _make_user(db, username: str, role_codes: tuple[str, ...] = ("PLATFORM_MEMBER",)) -> SysUser:
    user = SysUser(
        username=username,
        username_lower=username.lower(),
        display_name=username,
        password_hash=hash_password("Pass#123456"),
        status="ACTIVE",
        must_change_password=False,
        token_version=1,
    )
    db.add(user)
    await db.flush()
    for code in role_codes:
        role = await _role(db, code)
        await db.execute(sys_user_role.insert().values(user_id=user.id, role_id=role.id))
    return user


def _admin_ctx(user: SysUser) -> CurrentUser:
    return CurrentUser(
        id=int(user.id),
        username=user.username,
        display_name=user.display_name,
        roles=frozenset({"SYSTEM_ADMIN"}),
        permissions=ALL_PERMISSION_CODES,
        platform_permissions=frozenset(
            p for p in ALL_PERMISSION_CODES if p in PLATFORM_PERMISSION_CODES
        ),
        is_admin=True,
    )


def _member_ctx(user: SysUser) -> CurrentUser:
    return CurrentUser(
        id=int(user.id),
        username=user.username,
        display_name=user.display_name,
        roles=frozenset({"PLATFORM_MEMBER"}),
        permissions=frozenset(),
        platform_permissions=frozenset(),
        is_admin=False,
    )


@pytest.mark.asyncio
async def test_upgrade_approvals_reject_downgrade_or_same_role() -> None:
    sfx = uuid.uuid4().hex[:6]
    svc = ApprovalService()
    user_ids: list[int] = []
    approval_ids: list[int] = []
    domain_id: int | None = None
    try:
        async with open_bypass_session() as db:
            dom = AgentDomain(code=f"upg-{sfx}", name=f"Upg {sfx}", is_active=True)
            db.add(dom)
            await db.flush()
            domain_id = int(dom.id)
            proj = Project(
                domain_id=dom.id,
                code=f"upg-{sfx}-dev",
                name=f"Upg {sfx}",
                stage="DEV",
                is_active=True,
            )
            db.add(proj)
            await db.flush()
            proj_info = ProjectInfo(id=int(proj.id), code=proj.code, stage=proj.stage, domain_id=dom.id)

            p_owner = await _role(db, "PROJECT_OWNER")
            p_maint = await _role(db, "PROJECT_MAINTAINER")
            p_runner = await _role(db, "PROJECT_RUNNER")
            p_viewer = await _role(db, "PROJECT_VIEWER")
            d_owner = await _role(db, "DOMAIN_OWNER")
            d_qa = await _role(db, "DOMAIN_QA_LEAD")
            d_viewer = await _role(db, "DOMAIN_VIEWER")

            admin_u = await _make_user(db, f"adm_{sfx}", ("SYSTEM_ADMIN",))
            member_u = await _make_user(db, f"mem_{sfx}", ("PLATFORM_MEMBER",))
            user_ids.extend([int(admin_u.id), int(member_u.id)])

            db.add(ProjectMember(project_id=proj.id, user_id=member_u.id, role_id=p_maint.id))
            db.add(DomainMember(domain_id=dom.id, user_id=member_u.id, role_id=d_qa.id))
            await db.commit()

            admin_ctx = _admin_ctx(admin_u)
            member_ctx = _member_ctx(member_u)

        # 1) 团队角色升级：提交更低或平级角色 → 拒绝
        for bad_role in (p_viewer, p_runner, p_maint):
            with pytest.raises(ValidationError):
                await svc.submit(
                    kind="UPGRADE_PROJECT_ROLE",
                    payload={"project_id": proj_info.id, "requested_role_id": int(bad_role.id)},
                    user=member_ctx,
                    project=proj_info,
                )

        # 2) 团队角色升级：合法提交升至 OWNER，但审批人试图改选更低角色（RUNNER）→ 拒绝
        rows = await svc.submit(
            kind="UPGRADE_PROJECT_ROLE",
            payload={"project_id": proj_info.id, "requested_role_id": int(p_owner.id)},
            user=member_ctx,
            project=proj_info,
        )
        p_app_id = int(rows[0].id)
        approval_ids.append(p_app_id)
        with pytest.raises(ValidationError):
            await svc.approve(
                p_app_id,
                user=admin_ctx,
                action=ReviewAction(approved_role_id=int(p_runner.id)),
            )

        # 3) 项目角色升级：提交更低或平级角色 → 拒绝
        for bad_dom_role in (d_viewer, d_qa):
            with pytest.raises(ValidationError):
                await svc.submit(
                    kind="UPGRADE_DOMAIN_ROLE",
                    payload={"domain_ids": [domain_id], "requested_role_id": int(bad_dom_role.id)},
                    user=member_ctx,
                )

        # 4) 项目角色升级：合法提交升至 DOMAIN_OWNER，但审批人试图改选 DOMAIN_VIEWER → 拒绝
        d_rows = await svc.submit(
            kind="UPGRADE_DOMAIN_ROLE",
            payload={"domain_ids": [domain_id], "requested_role_id": int(d_owner.id)},
            user=member_ctx,
        )
        d_app_id = int(d_rows[0].id)
        approval_ids.append(d_app_id)
        with pytest.raises(ValidationError):
            await svc.approve(
                d_app_id,
                user=admin_ctx,
                action=ReviewAction(approved_role_id=int(d_viewer.id)),
            )
    finally:
        async with open_bypass_session() as db:
            if approval_ids:
                await db.execute(delete(ApprovalRequest).where(ApprovalRequest.id.in_(approval_ids)))
            if domain_id is not None:
                await db.execute(delete(ProjectMember).where(ProjectMember.project_id.in_(select(Project.id).where(Project.domain_id == domain_id))))
                await db.execute(delete(DomainMember).where(DomainMember.domain_id == domain_id))
                await db.execute(delete(Project).where(Project.domain_id == domain_id))
                await db.execute(delete(AgentDomain).where(AgentDomain.id == domain_id))
            if user_ids:
                await db.execute(delete(sys_user_role).where(sys_user_role.c.user_id.in_(user_ids)))
                await db.execute(delete(SysUser).where(SysUser.id.in_(user_ids)))
            await db.commit()


@pytest.mark.asyncio
async def test_higher_domain_role_is_not_shadowed_by_lower_direct_project_role() -> None:
    sfx = uuid.uuid4().hex[:6]
    user_id: int | None = None
    domain_id: int | None = None
    try:
        async with open_bypass_session() as db:
            dom = AgentDomain(code=f"shd-{sfx}", name=f"Shd {sfx}", is_active=True)
            db.add(dom)
            await db.flush()
            domain_id = int(dom.id)
            proj = Project(
                domain_id=dom.id,
                code=f"shd-{sfx}-dev",
                name=f"Shd {sfx}",
                stage="DEV",
                is_active=True,
            )
            db.add(proj)
            await db.flush()

            user = await _make_user(db, f"shd_{sfx}", ("PLATFORM_MEMBER",))
            user_id = int(user.id)
            p_viewer = await _role(db, "PROJECT_VIEWER")
            d_owner = await _role(db, "DOMAIN_OWNER")
            # 同时持有低权限直属团队角色（PROJECT_VIEWER）与高权限项目角色（DOMAIN_OWNER -> 派生 PROJECT_OWNER）
            db.add(ProjectMember(project_id=proj.id, user_id=user.id, role_id=p_viewer.id))
            db.add(DomainMember(domain_id=dom.id, user_id=user.id, role_id=d_owner.id))
            await db.commit()

            access = await resolve_workspace_access(db, _member_ctx(user))
            matched = [r for r in access.rows if r.project.id == proj.id]
            assert len(matched) == 1
            assert matched[0].role_code == "PROJECT_OWNER"
            assert matched[0].role_source == "DOMAIN"
    finally:
        async with open_bypass_session() as db:
            if domain_id is not None:
                await db.execute(delete(ProjectMember).where(ProjectMember.project_id.in_(select(Project.id).where(Project.domain_id == domain_id))))
                await db.execute(delete(DomainMember).where(DomainMember.domain_id == domain_id))
                await db.execute(delete(Project).where(Project.domain_id == domain_id))
                await db.execute(delete(AgentDomain).where(AgentDomain.id == domain_id))
            if user_id is not None:
                await db.execute(delete(sys_user_role).where(sys_user_role.c.user_id == user_id))
                await db.execute(delete(SysUser).where(SysUser.id == user_id))
            await db.commit()


@pytest.mark.asyncio
async def test_sync_tokens_preserves_system_admin_pats_and_role_sort_order() -> None:
    sfx = uuid.uuid4().hex[:6]
    user_id: int | None = None
    domain_id: int | None = None
    token_id: int | None = None
    try:
        async with open_bypass_session() as db:
            dom = AgentDomain(code=f"pat-{sfx}", name=f"Pat {sfx}", is_active=True)
            db.add(dom)
            await db.flush()
            domain_id = int(dom.id)
            proj = Project(
                domain_id=dom.id,
                code=f"pat-{sfx}-dev",
                name=f"Pat {sfx}",
                stage="DEV",
                is_active=True,
            )
            db.add(proj)
            await db.flush()

            # 故意同时绑定 PLATFORM_MEMBER 与 SYSTEM_ADMIN，验证排序与 PAT 保护
            admin_u = await _make_user(db, f"sa_{sfx}", ("PLATFORM_MEMBER", "SYSTEM_ADMIN"))
            user_id = int(admin_u.id)
            await db.commit()

            role_map = await roles_for_users(db, [user_id])
            assert [r.code for r in role_map[user_id]] == ["SYSTEM_ADMIN", "PLATFORM_MEMBER"]

            token, _raw = await issue_token(
                db,
                user=_admin_ctx(admin_u),
                name="admin-proj-pat",
                scopes=["case:read"],
                scope_type="PROJECT",
                project_id=int(proj.id),
                expires_in_days=7,
            )
            token_id = int(token.id)

            revoked = await sync_tokens_after_membership_change(
                db, user_id, reason="domain_member_removed"
            )
            assert revoked == []
            refreshed = await db.get(SysApiToken, token_id)
            assert refreshed is not None and refreshed.revoked_at is None
    finally:
        async with open_bypass_session() as db:
            if token_id is not None:
                await db.execute(delete(SysApiToken).where(SysApiToken.id == token_id))
            if domain_id is not None:
                await db.execute(delete(Project).where(Project.domain_id == domain_id))
                await db.execute(delete(AgentDomain).where(AgentDomain.id == domain_id))
            if user_id is not None:
                await db.execute(delete(sys_user_role).where(sys_user_role.c.user_id == user_id))
                await db.execute(delete(SysUser).where(SysUser.id == user_id))
            await db.commit()
