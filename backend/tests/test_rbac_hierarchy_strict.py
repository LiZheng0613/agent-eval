"""三层 RBAC 严格上下级权限控制（target < actor 管理，new <= actor 授权）全链路回归测试。"""

from __future__ import annotations

import uuid

import httpx
import pytest
from sqlalchemy import delete, insert, select
from test_rbac_and_onboarding import (
    _admin_headers,
    _domain,
    _login,
    _make_user,
    _project,
    _role,
)

from agent_eval.core.context import CurrentUser, ProjectInfo
from agent_eval.core.exceptions import ForbiddenError
from agent_eval.core.permissions import PLATFORM_PERMISSION_CODES, SYSTEM_ADMIN_CODE
from agent_eval.db.session import open_bypass_session
from agent_eval.main import app
from agent_eval.models.approval import ApprovalRequest
from agent_eval.models.user import (
    SysAuditLog,
    SysPermission,
    SysRole,
    SysUser,
    sys_role_permission,
    sys_user_role,
)
from agent_eval.models.workspace import DomainMember, ProjectMember, SysApiToken
from agent_eval.services.approvals.handlers.base import ReviewAction
from agent_eval.services.approvals.service import ApprovalService
from agent_eval.services.auth.seed import sync_auth_seed
from agent_eval.services.auth.service import load_user_auth


async def _user_ctx(db, user: SysUser) -> CurrentUser:
    roles, perms = await load_user_auth(db, int(user.id))
    return CurrentUser(
        id=int(user.id),
        username=str(user.username),
        display_name=str(user.display_name),
        roles=roles,
        permissions=perms,
        platform_permissions=frozenset(p for p in perms if p in PLATFORM_PERMISSION_CODES),
        is_admin=SYSTEM_ADMIN_CODE in roles,
    )

pytestmark = [pytest.mark.asyncio, pytest.mark.postgres_rls]


async def _perm_map(db) -> dict[str, int]:
    rows = (await db.execute(select(SysPermission))).scalars().all()
    return {str(row.code): int(row.id) for row in rows}


async def _create_custom_role(
    db,
    *,
    code: str,
    scope: str,
    perm_codes: tuple[str, ...],
    dev_role_id: int | None = None,
    qa_role_id: int | None = None,
) -> SysRole:
    role = SysRole(
        code=code,
        name=code,
        scope=scope,
        status="ACTIVE",
        data_scope="ALL",
        dev_role_id=dev_role_id,
        qa_role_id=qa_role_id,
    )
    db.add(role)
    await db.flush()
    pmap = await _perm_map(db)
    for perm in perm_codes:
        await db.execute(
            insert(sys_role_permission).values(role_id=role.id, permission_id=pmap[perm])
        )
    return role


async def _cleanup(
    *,
    user_ids: list[int],
    role_ids: list[int],
    approval_ids: list[int] | None = None,
) -> None:
    async with open_bypass_session() as db:
        if approval_ids:
            await db.execute(delete(ApprovalRequest).where(ApprovalRequest.id.in_(approval_ids)))
        if user_ids:
            await db.execute(delete(SysApiToken).where(SysApiToken.user_id.in_(user_ids)))
            await db.execute(delete(ProjectMember).where(ProjectMember.user_id.in_(user_ids)))
            await db.execute(delete(DomainMember).where(DomainMember.user_id.in_(user_ids)))
            await db.execute(delete(sys_user_role).where(sys_user_role.c.user_id.in_(user_ids)))
            await db.execute(delete(SysAuditLog).where(SysAuditLog.actor_id.in_(user_ids)))
            await db.execute(delete(SysUser).where(SysUser.id.in_(user_ids)))
        if role_ids:
            await db.execute(
                delete(sys_role_permission).where(sys_role_permission.c.role_id.in_(role_ids))
            )
            await db.execute(delete(SysRole).where(SysRole.id.in_(role_ids)))
        await db.commit()


async def test_platform_user_and_role_strict_hierarchy() -> None:
    """平台层：非超管不可操作同级/更高权限账号与角色，也不能通过派生绑定越权。"""
    sfx = uuid.uuid4().hex[:6]
    user_ids: list[int] = []
    role_ids: list[int] = []

    async with open_bypass_session() as db:
        await sync_auth_seed(db)
        user_mgr_role = await _create_custom_role(
            db,
            code=f"PLAT_USER_MGR_{sfx.upper()}",
            scope="PLATFORM",
            perm_codes=(
                "user:read",
                "user:write",
                "user:reset_password",
                "role:read",
                "role:write",
                "role:assign",
            ),
        )
        higher_ops_role = await _create_custom_role(
            db,
            code=f"PLAT_OPS_HIGH_{sfx.upper()}",
            scope="PLATFORM",
            perm_codes=("ops:workers:read", "ops:workers:drain", "ops:platform:read", "audit:read"),
        )
        role_ids.extend([user_mgr_role.id, higher_ops_role.id])

        mgr1 = await _make_user(db, f"hmgr1_{sfx}", platform_roles=(user_mgr_role.code,))
        mgr2 = await _make_user(db, f"hmgr2_{sfx}", platform_roles=(user_mgr_role.code,))
        auditor = await _make_user(db, f"haud_{sfx}", platform_roles=("PLATFORM_AUDITOR",))
        ops_high = await _make_user(db, f"hops_{sfx}", platform_roles=(higher_ops_role.code,))
        normal = await _make_user(db, f"hnorm_{sfx}")
        user_ids.extend([mgr1.id, mgr2.id, auditor.id, ops_high.id, normal.id])
        proj_owner = await _role(db, "PROJECT_OWNER")
        member_role = await _role(db, "PLATFORM_MEMBER")
        await db.commit()

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://t/api/v1"
        ) as client:
            _, mgr1_h = await _login(client, f"hmgr1_{sfx}")

            # 1. /users 与 /roles 返回准确的 can_manage / grantable 标志
            # 用户表可能已累积超过单页上限，跨页收集后再断言，避免数量增长导致误报。
            listed_users: list[dict[str, object]] = []
            user_page = 1
            while user_page <= 100:
                page_body = (
                    await client.get(
                        "/users",
                        headers=mgr1_h,
                        params={"page": user_page, "page_size": 100},
                    )
                ).json()
                page_items = page_body.get("items") or []
                listed_users.extend(page_items)
                if not page_items or len(listed_users) >= int(
                    page_body.get("total") or 0
                ):
                    break
                user_page += 1
            by_id = {item["id"]: item for item in listed_users}
            assert by_id[normal.id]["can_manage"] is True
            assert by_id[mgr2.id]["can_manage"] is False
            assert by_id[auditor.id]["can_manage"] is False
            assert by_id[ops_high.id]["can_manage"] is False

            listed_roles = (await client.get("/roles", headers=mgr1_h)).json()
            r_by_code = {item["code"]: item for item in listed_roles}
            assert r_by_code[user_mgr_role.code]["can_manage"] is False
            assert r_by_code[user_mgr_role.code]["grantable"] is True
            assert r_by_code["PLATFORM_AUDITOR"]["can_manage"] is False
            assert r_by_code["PLATFORM_AUDITOR"]["grantable"] is False
            assert r_by_code["PLATFORM_MEMBER"]["grantable"] is True

            # 2. 低/同级禁止操作：停用、重置密码、改角色均应 403
            for target_id in (mgr2.id, auditor.id, ops_high.id):
                assert (
                    await client.patch(
                        f"/users/{target_id}",
                        headers=mgr1_h,
                        json={"status": "DISABLED"},
                    )
                ).status_code == 403
                assert (
                    await client.post(f"/users/{target_id}/reset-password", headers=mgr1_h)
                ).status_code == 403
                assert (
                    await client.put(
                        f"/users/{target_id}/roles",
                        headers=mgr1_h,
                        json={"role_ids": [member_role.id]},
                    )
                ).status_code == 403

            # 3. 严格高于下级（普通成员）仍可正常管理
            ok_patch = await client.patch(
                f"/users/{normal.id}",
                headers=mgr1_h,
                json={"display_name": "已修改普通成员"},
            )
            assert ok_patch.status_code == 200, ok_patch.text
            ok_reset = await client.post(f"/users/{normal.id}/reset-password", headers=mgr1_h)
            assert ok_reset.status_code == 200, ok_reset.text

            # 4. role:write 非超管不得修改同级自身角色或更高角色，也不得绑定超出自身权限的派生角色
            assert (
                await client.patch(
                    f"/roles/{user_mgr_role.id}",
                    headers=mgr1_h,
                    json={"name": "尝试改自己同级角色"},
                )
            ).status_code == 403
            assert (
                await client.put(
                    f"/roles/{higher_ops_role.id}/permissions",
                    headers=mgr1_h,
                    json={"permission_codes": ["ops:workers:read"]},
                )
            ).status_code == 403
            assert (
                await client.post(
                    "/roles",
                    headers=mgr1_h,
                    json={
                        "code": f"BAD_DOM_{sfx.upper()}",
                        "name": "越权派生项目角色",
                        "scope": "DOMAIN",
                        "permission_codes": [],
                        "dev_role_id": proj_owner.id,
                    },
                )
            ).status_code == 403
    finally:
        await _cleanup(user_ids=user_ids, role_ids=role_ids)


async def test_domain_and_project_member_strict_hierarchy() -> None:
    """项目层与团队层：同级负责人数 ≥ 2 亦不可互踢，仅上一级可操作下级；交叉角色互不可操作。"""
    sfx = uuid.uuid4().hex[:6]
    user_ids: list[int] = []
    role_ids: list[int] = []

    async with open_bypass_session() as db:
        await sync_auth_seed(db)
        dom = await _domain(db, "ask-bill")
        dev_proj = await _project(db, "ask-bill-dev")
        qa_proj = await _project(db, "ask-bill-qa")

        dom_owner_role = await _role(db, "DOMAIN_OWNER")
        dom_dev_role = await _role(db, "DOMAIN_DEV_LEAD")
        dom_viewer_role = await _role(db, "DOMAIN_VIEWER")
        proj_owner_role = await _role(db, "PROJECT_OWNER")
        proj_maint_role = await _role(db, "PROJECT_MAINTAINER")
        proj_runner_role = await _role(db, "PROJECT_RUNNER")
        proj_viewer_role = await _role(db, "PROJECT_VIEWER")

        # 仅含成员管理、无资产/业务写权的低权自定义角色
        low_dom_mgr = await _create_custom_role(
            db,
            code=f"LOW_DOM_MGR_{sfx.upper()}",
            scope="DOMAIN",
            perm_codes=("domain:read", "domain:members:manage"),
            dev_role_id=proj_viewer_role.id,
            qa_role_id=proj_viewer_role.id,
        )
        low_proj_mgr = await _create_custom_role(
            db,
            code=f"LOW_PROJ_MGR_{sfx.upper()}",
            scope="PROJECT",
            perm_codes=("project:read", "project:members:manage"),
        )
        role_ids.extend([low_dom_mgr.id, low_proj_mgr.id])

        d_owner1 = await _make_user(db, f"do1_{sfx}", domain_memberships=(("ask-bill", "DOMAIN_OWNER"),))
        d_owner2 = await _make_user(db, f"do2_{sfx}", domain_memberships=(("ask-bill", "DOMAIN_OWNER"),))
        d_qalead = await _make_user(db, f"dq_{sfx}", domain_memberships=(("ask-bill", "DOMAIN_QA_LEAD"),))
        d_low = await _make_user(db, f"dl_{sfx}", domain_memberships=(("ask-bill", low_dom_mgr.code),))
        d_view_plus = await _make_user(
            db,
            f"dvp_{sfx}",
            domain_memberships=(("ask-bill", "DOMAIN_VIEWER"),),
            project_memberships=(("ask-bill-dev", "PROJECT_RUNNER"),),
        )
        p_owner1 = await _make_user(db, f"po1_{sfx}", project_memberships=(("ask-bill-dev", "PROJECT_OWNER"),))
        p_owner2 = await _make_user(db, f"po2_{sfx}", project_memberships=(("ask-bill-dev", "PROJECT_OWNER"),))
        p_maint = await _make_user(db, f"pm_{sfx}", project_memberships=(("ask-bill-dev", "PROJECT_MAINTAINER"),))
        p_low = await _make_user(db, f"pl_{sfx}", project_memberships=(("ask-bill-dev", low_proj_mgr.code),))
        candidate = await _make_user(db, f"cand_{sfx}")
        user_ids.extend(
            [
                d_owner1.id,
                d_owner2.id,
                d_qalead.id,
                d_low.id,
                d_view_plus.id,
                p_owner1.id,
                p_owner2.id,
                p_maint.id,
                p_low.id,
                candidate.id,
            ]
        )
        await db.commit()

        async def _dm_id(uid: int) -> int:
            return int(
                (
                    await db.execute(
                        select(DomainMember.id).where(
                            DomainMember.domain_id == dom.id, DomainMember.user_id == uid
                        )
                    )
                ).scalar_one()
            )

        async def _pm_id(uid: int) -> int:
            return int(
                (
                    await db.execute(
                        select(ProjectMember.id).where(
                            ProjectMember.project_id == dev_proj.id, ProjectMember.user_id == uid
                        )
                    )
                ).scalar_one()
            )

        dm_owner2_id = await _dm_id(d_owner2.id)
        dm_qalead_id = await _dm_id(d_qalead.id)
        dm_low_id = await _dm_id(d_low.id)
        pm_owner1_id = await _pm_id(p_owner1.id)
        pm_owner2_id = await _pm_id(p_owner2.id)
        pm_maint_id = await _pm_id(p_maint.id)
        pm_view_plus_id = await _pm_id(d_view_plus.id)

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://t/api/v1"
        ) as client:
            _, adm_h = await _login(client, "admin") if False else ("", await _admin_headers(client))
            _, do1_h = await _login(client, f"do1_{sfx}")
            _, dlow_h = await _login(client, f"dl_{sfx}")
            _, po1_h = await _login(client, f"po1_{sfx}")
            _, plow_h = await _login(client, f"pl_{sfx}")

            # ---- 项目层 ----
            # DOMAIN_OWNER 可授权 <= 自身（新增另一位 DOMAIN_OWNER）
            add_peer_dom = await client.post(
                f"/workspaces/domains/{dom.id}/members",
                headers=do1_h,
                json={"user_id": candidate.id, "role_id": dom_owner_role.id},
            )
            assert add_peer_dom.status_code == 201, add_peer_dom.text
            # 同级 DOMAIN_OWNER 之间互不能降级或移出（403），即使项目里有多个 DOMAIN_OWNER
            assert (
                await client.patch(
                    f"/workspaces/domains/{dom.id}/members/{dm_owner2_id}",
                    headers=do1_h,
                    json={"role_id": dom_viewer_role.id},
                )
            ).status_code == 403
            assert (
                await client.delete(
                    f"/workspaces/domains/{dom.id}/members/{dm_owner2_id}",
                    headers=do1_h,
                )
            ).status_code == 403
            # DOMAIN_OWNER 可以降级 / 移出下级 DOMAIN_QA_LEAD 与低权自定义成员
            assert (
                await client.patch(
                    f"/workspaces/domains/{dom.id}/members/{dm_qalead_id}",
                    headers=do1_h,
                    json={"role_id": dom_viewer_role.id},
                )
            ).status_code == 200
            # 低权自定义项目管理员不能授予高权限、也不能操作 DOMAIN_OWNER
            assert (
                await client.post(
                    f"/workspaces/domains/{dom.id}/members",
                    headers=dlow_h,
                    json={"user_id": candidate.id, "role_id": dom_dev_role.id},
                )
            ).status_code == 403
            assert (
                await client.delete(
                    f"/workspaces/domains/{dom.id}/members/{dm_owner2_id}",
                    headers=dlow_h,
                )
            ).status_code == 403
            # 平台超管仍可正常移出同级 DOMAIN_OWNER
            cand_dm_id = (
                await client.get(f"/workspaces/domains/{dom.id}/members", headers=adm_h)
            ).json()
            cand_dm_row = next(m for m in cand_dm_id if m["user_id"] == candidate.id)
            assert cand_dm_row["can_manage"] is True
            assert (
                await client.delete(
                    f"/workspaces/domains/{dom.id}/members/{cand_dm_row['id']}",
                    headers=adm_h,
                )
            ).status_code == 200

            # 检查成员列表 can_manage 与 /workspaces/roles?grantable 标志
            dom_members_for_do1 = (
                await client.get(f"/workspaces/domains/{dom.id}/members", headers=do1_h)
            ).json()
            dm_flags = {m["user_id"]: m["can_manage"] for m in dom_members_for_do1}
            assert dm_flags[d_owner2.id] is False
            assert dm_flags[d_low.id] is True

            # ---- 团队层 ----
            # 两位直属 PROJECT_OWNER 互不能降级或移出（403）
            assert (
                await client.patch(
                    f"/workspaces/projects/{dev_proj.id}/members/{pm_owner2_id}",
                    headers=po1_h,
                    json={"role_code": "PROJECT_RUNNER"},
                )
            ).status_code == 403
            assert (
                await client.delete(
                    f"/workspaces/projects/{dev_proj.id}/members/{pm_owner2_id}",
                    headers=po1_h,
                )
            ).status_code == 403
            # 低权自定义团队管理员（仅有 project:members:manage）不能降级或移除 PROJECT_MAINTAINER / PROJECT_OWNER
            assert (
                await client.patch(
                    f"/workspaces/projects/{dev_proj.id}/members/{pm_maint_id}",
                    headers=plow_h,
                    json={"role_code": "PROJECT_VIEWER"},
                )
            ).status_code == 403
            assert (
                await client.delete(
                    f"/workspaces/projects/{dev_proj.id}/members/{pm_maint_id}",
                    headers=plow_h,
                )
            ).status_code == 403
            # 直属 PROJECT_OWNER 可以管理下级（含同时作为 DOMAIN_VIEWER 的直属 PROJECT_RUNNER）
            assert (
                await client.patch(
                    f"/workspaces/projects/{dev_proj.id}/members/{pm_maint_id}",
                    headers=po1_h,
                    json={"role_code": "PROJECT_RUNNER"},
                )
            ).status_code == 200
            assert (
                await client.delete(
                    f"/workspaces/projects/{dev_proj.id}/members/{pm_view_plus_id}",
                    headers=po1_h,
                )
            ).status_code == 200
            # 上层 DOMAIN_OWNER 可在子团队管理并移除直属 PROJECT_OWNER
            assert (
                await client.patch(
                    f"/workspaces/projects/{dev_proj.id}/members/{pm_owner1_id}",
                    headers=do1_h,
                    json={"role_code": "PROJECT_MAINTAINER"},
                )
            ).status_code == 200
            assert (
                await client.delete(
                    f"/workspaces/projects/{dev_proj.id}/members/{pm_owner2_id}",
                    headers=do1_h,
                )
            ).status_code == 200

            # /workspaces/roles?scope=PROJECT&project_id=... 准确标注 grantable
            proj_roles_low = (
                await client.get(
                    "/workspaces/roles",
                    headers=plow_h,
                    params={"scope": "PROJECT", "project_id": dev_proj.id},
                )
            ).json()
            g_map = {r["code"]: r["grantable"] for r in proj_roles_low}
            assert g_map["PROJECT_OWNER"] is False
            assert g_map["PROJECT_MAINTAINER"] is False
            assert g_map[low_proj_mgr.code] is True

            # 清理测试域低权成员
            assert (
                await client.delete(
                    f"/workspaces/domains/{dom.id}/members/{dm_low_id}",
                    headers=do1_h,
                )
            ).status_code == 200
            _ = qa_proj, proj_owner_role, proj_maint_role, proj_runner_role
    finally:
        await _cleanup(user_ids=user_ids, role_ids=role_ids)


async def test_access_approval_enforces_reviewer_hierarchy() -> None:
    """审批流：低权成员审批者不得批准高于自身权限的角色，也不得审批升级同级/高权限成员。"""
    sfx = uuid.uuid4().hex[:6]
    user_ids: list[int] = []
    role_ids: list[int] = []
    approval_ids: list[int] = []

    async with open_bypass_session() as db:
        await sync_auth_seed(db)
        dev_proj = await _project(db, "ask-bill-dev")
        proj_owner_role = await _role(db, "PROJECT_OWNER")
        proj_runner_role = await _role(db, "PROJECT_RUNNER")
        low_proj_mgr = await _create_custom_role(
            db,
            code=f"APP_LOW_MGR_{sfx.upper()}",
            scope="PROJECT",
            perm_codes=("project:read", "project:members:manage"),
        )
        role_ids.append(low_proj_mgr.id)

        reviewer_u = await _make_user(
            db, f"aprev_{sfx}", project_memberships=(("ask-bill-dev", low_proj_mgr.code),)
        )
        joiner_u = await _make_user(db, f"apjoin_{sfx}")
        peer_u = await _make_user(
            db, f"appeer_{sfx}", project_memberships=(("ask-bill-dev", "PROJECT_MAINTAINER"),)
        )
        user_ids.extend([reviewer_u.id, joiner_u.id, peer_u.id])
        await db.commit()

        reviewer_ctx = await _user_ctx(db, reviewer_u)
        joiner_ctx = await _user_ctx(db, joiner_u)
        peer_ctx = await _user_ctx(db, peer_u)
        info = ProjectInfo(
            id=int(dev_proj.id),
            code=str(dev_proj.code),
            stage=str(dev_proj.stage),
            domain_id=int(dev_proj.domain_id),
        )

    svc = ApprovalService()
    try:
        # 场景 1：新人申请加入为 RUNNER，低权审批人强行审批（无论是否改选 OWNER）都因超出自身权限被 403
        join_rows = await svc.submit(
            kind="JOIN_PROJECT",
            payload={"project_id": info.id, "requested_role_id": proj_runner_role.id, "reason": "t"},
            user=joiner_ctx,
            project=info,
        )
        join_id = int(join_rows[0].id)
        approval_ids.append(join_id)
        with pytest.raises(ForbiddenError):
            await svc.approve(
                join_id,
                user=reviewer_ctx,
                action=ReviewAction(approved_role_id=proj_owner_role.id),
            )

        # 场景 2：已有 PROJECT_MAINTAINER 成员申请升级，低权审批人即使审批为低角色也因无权操作高权成员被 403
        up_rows = await svc.submit(
            kind="UPGRADE_PROJECT_ROLE",
            payload={"project_id": info.id, "requested_role_id": proj_owner_role.id, "reason": "t"},
            user=peer_ctx,
            project=info,
        )
        up_id = int(up_rows[0].id)
        approval_ids.append(up_id)
        with pytest.raises(ForbiddenError):
            await svc.approve(
                up_id,
                user=reviewer_ctx,
                action=ReviewAction(approved_role_id=low_proj_mgr.id),
            )

        # 场景 3：项目层 DOMAIN 审批同样阻止低权审批人赋高权或升级平级/高权成员
        async with open_bypass_session() as db:
            dom = await _domain(db, "ask-bill")
            dom_owner_role = await _role(db, "DOMAIN_OWNER")
            dom_viewer_role = await _role(db, "DOMAIN_VIEWER")
            proj_viewer_role = await _role(db, "PROJECT_VIEWER")
            low_dom_mgr = await _create_custom_role(
                db,
                code=f"APP_LOW_DOM_{sfx.upper()}",
                scope="DOMAIN",
                perm_codes=("domain:read", "domain:members:manage"),
                dev_role_id=proj_viewer_role.id,
                qa_role_id=proj_viewer_role.id,
            )
            role_ids.append(low_dom_mgr.id)
            dom_rev_u = await _make_user(
                db, f"drev_{sfx}", domain_memberships=(("ask-bill", low_dom_mgr.code),)
            )
            dom_peer_u = await _make_user(
                db, f"dpeer_{sfx}", domain_memberships=(("ask-bill", "DOMAIN_QA_LEAD"),)
            )
            user_ids.extend([dom_rev_u.id, dom_peer_u.id])
            await db.commit()
            dom_rev_ctx = await _user_ctx(db, dom_rev_u)
            dom_peer_ctx = await _user_ctx(db, dom_peer_u)
            dom_id = int(dom.id)

        dj_rows = await svc.submit(
            kind="JOIN_DOMAIN",
            payload={"domain_ids": [dom_id], "requested_role_id": dom_viewer_role.id, "reason": "t"},
            user=joiner_ctx,
        )
        dj_id = int(dj_rows[0].id)
        approval_ids.append(dj_id)
        with pytest.raises(ForbiddenError):
            await svc.approve(
                dj_id,
                user=dom_rev_ctx,
                action=ReviewAction(approved_role_id=dom_owner_role.id),
            )

        du_rows = await svc.submit(
            kind="UPGRADE_DOMAIN_ROLE",
            payload={"domain_ids": [dom_id], "requested_role_id": dom_owner_role.id, "reason": "t"},
            user=dom_peer_ctx,
        )
        du_id = int(du_rows[0].id)
        approval_ids.append(du_id)
        with pytest.raises(ForbiddenError):
            await svc.approve(
                du_id,
                user=dom_rev_ctx,
                action=ReviewAction(approved_role_id=low_dom_mgr.id),
            )
    finally:
        await _cleanup(user_ids=user_ids, role_ids=role_ids, approval_ids=approval_ids)
