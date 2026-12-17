"""Round 1 WP-01 回归测试：认证、RBAC、Onboarding 与统一审批闭环。

覆盖 R1-A01 ~ R1-A07 / R1-D01 / R1-D02：
- R1-A01：失效签发者邀请码 410 不得提前提交注册账号，且吊销独立事务持久化；
- R1-A02：非 CASE 审批并发终态不被覆盖（populate_existing + 条件状态迁移）；
- R1-A03：批量域角色接口收口在途 ACCESS 审批并吊销历史邀请码；
- R1-A04：所有 is_pat 令牌 /auth/me 不回显 SYSTEM_ADMIN，平台接口仍 403；
- R1-A05：跨项目审批裁决 / 证据入口先校验项目锁，不泄露状态 / 类型 oracle；
- R1-A06：/approvals/summary outgoing_pending 与 outgoing 列表共享令牌范围过滤；
- R1-A07：项目成员列表 inherited_members 显式 can_manage=False；
- R1-D01：审批提交 X-Project-Id 严格校验（缺失 / 空白为 None，显式非法 400/403/404）；
- R1-D02：withdraw 仅申请人本人可用，管理员走 reject。
"""

from __future__ import annotations

import asyncio
import secrets
import uuid

import httpx
import pytest
from sqlalchemy import delete, func, select, update
from test_rbac_and_onboarding import (
    PASSWORD,
    _domain,
    _login,
    _make_user,
    _project,
    _role,
)

from agent_eval.core.config import settings
from agent_eval.core.context import CurrentUser
from agent_eval.core.exceptions import ConflictError
from agent_eval.core.permissions import ALL_PERMISSION_CODES
from agent_eval.core.security import hash_api_token
from agent_eval.db.base import now
from agent_eval.db.session import open_bypass_session
from agent_eval.main import app
from agent_eval.models.approval import ApprovalRequest
from agent_eval.models.notification import NotificationDelivery, NotificationEvent
from agent_eval.models.user import SysAuditLog, SysUser
from agent_eval.models.workspace import (
    DomainMember,
    ProjectInvite,
    ProjectMember,
    SysApiToken,
)
from agent_eval.services.approvals import ApprovalService
from agent_eval.services.approvals.handlers.base import ReviewAction
from agent_eval.services.workspaces.onboarding import hash_invite_code

pytestmark = [pytest.mark.asyncio]
BASE = "http://t/api/v1"


# --------------------------------------------------------------------------- #
# 测试辅助
# --------------------------------------------------------------------------- #
async def _admin_headers(client: httpx.AsyncClient) -> dict:
    resp = await client.post(
        "/auth/login",
        json={"username": settings.admin_username, "password": settings.admin_password},
    )
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


async def _admin_context() -> CurrentUser:
    async with open_bypass_session() as db:
        uid = await db.scalar(
            select(SysUser.id).where(SysUser.username == settings.admin_username)
        )
    assert uid is not None
    return CurrentUser(
        id=int(uid),
        username=settings.admin_username,
        display_name="管理员",
        roles=frozenset({"SYSTEM_ADMIN"}),
        permissions=frozenset(ALL_PERMISSION_CODES),
        is_admin=True,
    )


async def _max_audit_id() -> int:
    async with open_bypass_session() as db:
        value = await db.scalar(select(func.max(SysAuditLog.id)))
    return int(value or 0)


async def _purge_audits_after(max_id: int) -> None:
    async with open_bypass_session() as db:
        await db.execute(delete(SysAuditLog).where(SysAuditLog.id > int(max_id)))
        await db.commit()


async def _purge_notifications_for_approvals(approval_ids: list[int]) -> None:
    if not approval_ids:
        return
    resource_ids = [str(item) for item in approval_ids]
    async with open_bypass_session() as db:
        event_ids = (
            await db.execute(
                select(NotificationEvent.id).where(
                    NotificationEvent.resource_type == "approval_request",
                    NotificationEvent.resource_id.in_(resource_ids),
                )
            )
        ).scalars().all()
        if event_ids:
            await db.execute(
                delete(NotificationDelivery).where(
                    NotificationDelivery.event_id.in_(list(event_ids))
                )
            )
            await db.execute(
                delete(NotificationEvent).where(NotificationEvent.id.in_(list(event_ids)))
            )
            await db.commit()


async def _purge_users(user_ids: list[int]) -> None:
    if not user_ids:
        return
    async with open_bypass_session() as db:
        await db.execute(delete(ProjectMember).where(ProjectMember.user_id.in_(user_ids)))
        await db.execute(delete(DomainMember).where(DomainMember.user_id.in_(user_ids)))
        await db.execute(delete(SysApiToken).where(SysApiToken.user_id.in_(user_ids)))
        await db.execute(delete(SysUser).where(SysUser.id.in_(user_ids)))
        await db.commit()


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=BASE
    )


def _approval_row(
    *,
    requested_by_id: int,
    requested_by_name: str,
    project_id: int | None = None,
    domain_id: int | None = None,
    kind: str = "JOIN_PROJECT",
    status: str = "PENDING",
    detail: dict | None = None,
) -> ApprovalRequest:
    return ApprovalRequest(
        kind=kind,
        category="ACCESS",
        status=status,
        target_scope="DOMAIN" if domain_id is not None else "PROJECT",
        source_domain_id=domain_id,
        target_domain_id=domain_id,
        source_project_id=project_id,
        target_project_id=project_id,
        resource_type="domain_member" if domain_id is not None else "project_member",
        resource_code=f"R1-{uuid.uuid4().hex[:8]}",
        title=f"R1-WP01 {kind} {status}",
        requested_by_id=requested_by_id,
        requested_by_name=requested_by_name,
        detail_json=detail or {},
        dedupe_key=f"R1-WP01:{uuid.uuid4().hex}",
    )


# --------------------------------------------------------------------------- #
# R1-A01
# --------------------------------------------------------------------------- #
async def test_r1_a01_invalid_invite_issuer_does_not_commit_registration() -> None:
    sfx = uuid.uuid4().hex[:6]
    creator_name = f"r1a01_creator_{sfx}"
    newcomer = f"r1a01_new_{sfx}"
    max_audit = await _max_audit_id()
    invite_id: int | None = None
    creator_id: int | None = None
    try:
        async with open_bypass_session() as db:
            dev = await _project(db, "ask-bill-dev")
            viewer = await _role(db, "PROJECT_VIEWER")
            creator = await _make_user(
                db,
                creator_name,
                project_memberships=(("ask-bill-dev", "PROJECT_OWNER"),),
            )
            creator.status = "DISABLED"
            raw_code = "A01" + secrets.token_hex(4).upper()
            invite = ProjectInvite(
                target_type="PROJECT",
                project_id=dev.id,
                role_id=viewer.id,
                code_prefix=raw_code[:4],
                code_hash=hash_invite_code(raw_code),
                max_uses=1,
                used_count=0,
                created_by=creator.id,
            )
            db.add(invite)
            await db.commit()
            invite_id = int(invite.id)
            creator_id = int(creator.id)

        async with _client() as client:
            resp = await client.post(
                "/auth/register",
                json={
                    "username": newcomer,
                    "display_name": "A01 新用户",
                    "password": PASSWORD,
                    "invite_code": raw_code,
                },
            )
            assert resp.status_code == 410, resp.text
            assert resp.json()["code"] == "INVITE_ISSUER_INVALID"
            login = await client.post(
                "/auth/login", json={"username": newcomer, "password": PASSWORD}
            )
            assert login.status_code == 401, login.text

        async with open_bypass_session() as db:
            user = await db.scalar(
                select(SysUser).where(SysUser.username_lower == newcomer.lower())
            )
            assert user is None, "410 注册失败不得残留 ACTIVE 账号"
            invite = await db.get(ProjectInvite, int(invite_id))
            assert invite is not None and invite.revoked_at is not None
            success_audits = (
                await db.execute(
                    select(SysAuditLog).where(
                        SysAuditLog.id > max_audit,
                        SysAuditLog.action == "auth.register",
                        SysAuditLog.success.is_(True),
                    )
                )
            ).scalars().all()
            assert success_audits == [], "410 失败后不得写入成功注册审计"
    finally:
        async with open_bypass_session() as db:
            if invite_id is not None:
                await db.execute(delete(ProjectInvite).where(ProjectInvite.id == invite_id))
            if creator_id is not None:
                await db.execute(delete(ProjectMember).where(ProjectMember.user_id == creator_id))
                await db.execute(delete(SysUser).where(SysUser.id == creator_id))
            await db.commit()
        await _purge_audits_after(max_audit)


# --------------------------------------------------------------------------- #
# R1-A02
# --------------------------------------------------------------------------- #
async def test_r1_a02_non_case_approve_concurrent_terminal_is_not_overwritten() -> None:
    sfx = uuid.uuid4().hex[:8]
    joiner_name = f"r1a02_joiner_{sfx}"
    max_audit = await _max_audit_id()
    approval_id: int | None = None
    joiner_id: int | None = None
    dev_id: int | None = None
    try:
        admin = await _admin_context()
        async with open_bypass_session() as db:
            dev = await _project(db, "ask-bill-dev")
            viewer = await _role(db, "PROJECT_VIEWER")
            joiner = await _make_user(db, joiner_name)
            row = _approval_row(
                requested_by_id=int(joiner.id),
                requested_by_name=joiner.username,
                project_id=int(dev.id),
                domain_id=int(dev.domain_id),
                detail={
                    "requested_role_id": int(viewer.id),
                    "requested_role_code": "PROJECT_VIEWER",
                },
            )
            db.add(row)
            await db.commit()
            approval_id = int(row.id)
            joiner_id = int(joiner.id)
            dev_id = int(dev.id)

        ready = asyncio.Event()

        async def external_winner() -> None:
            async with open_bypass_session() as db:
                await db.execute(
                    select(ApprovalRequest.id)
                    .where(ApprovalRequest.id == approval_id)
                    .with_for_update()
                )
                await db.execute(
                    update(ApprovalRequest)
                    .where(ApprovalRequest.id == approval_id)
                    .values(
                        status="APPROVED",
                        review_comment="external-winner",
                        reviewer_id=admin.id,
                        reviewer_name="external",
                        reviewed_at=now(),
                    )
                )
                ready.set()
                await asyncio.sleep(0.6)
                await db.commit()

        external = asyncio.create_task(external_winner())
        await asyncio.wait_for(ready.wait(), timeout=5)
        approve_task = asyncio.create_task(
            ApprovalService().approve(
                int(approval_id),
                user=admin,
                action=ReviewAction(comment="loser-must-not-win"),
            )
        )
        try:
            with pytest.raises(ConflictError):
                await asyncio.wait_for(approve_task, timeout=10)
        finally:
            await asyncio.wait_for(external, timeout=10)

        async with open_bypass_session() as db:
            row = await db.get(ApprovalRequest, int(approval_id))
            assert row is not None
            assert row.status == "APPROVED"
            assert row.review_comment == "external-winner", "并发终态不得被旧快照覆盖"
            member_count = int(
                await db.scalar(
                    select(func.count())
                    .select_from(ProjectMember)
                    .where(
                        ProjectMember.project_id == int(dev_id),
                        ProjectMember.user_id == int(joiner_id),
                    )
                )
                or 0
            )
            assert member_count == 0, "第二个并发 approve 不得重复执行 Handler 写入成员"
            approve_audits = (
                await db.execute(
                    select(SysAuditLog).where(
                        SysAuditLog.action == "approval.approved",
                        SysAuditLog.resource == "approval_request",
                        SysAuditLog.resource_id == str(int(approval_id)),
                    )
                )
            ).scalars().all()
            assert approve_audits == [], "并发失败方不得写入 approval.approved 审计"
    finally:
        async with open_bypass_session() as db:
            if approval_id is not None:
                await db.execute(delete(ApprovalRequest).where(ApprovalRequest.id == approval_id))
            await db.commit()
        await _purge_users([joiner_id] if joiner_id is not None else [])
        await _purge_audits_after(max_audit)


async def test_r1_a02_conditional_status_transition_rejects_stale_row() -> None:
    """条件 UPDATE 校验 rowcount：ORM 旧状态为 PENDING 但库内已 APPROVED 时必须 409。"""
    sfx = uuid.uuid4().hex[:8]
    max_audit = await _max_audit_id()
    approval_id: int | None = None
    requester_id: int | None = None
    try:
        async with open_bypass_session() as db:
            dev = await _project(db, "ask-bill-dev")
            requester = await _make_user(db, f"r1a02_stale_{sfx}")
            row = _approval_row(
                requested_by_id=int(requester.id),
                requested_by_name=requester.username,
                project_id=int(dev.id),
                domain_id=int(dev.domain_id),
            )
            db.add(row)
            await db.commit()
            approval_id = int(row.id)
            requester_id = int(requester.id)

        service = ApprovalService()
        async with open_bypass_session() as db:
            loaded = await service._load(db, int(approval_id))
            assert loaded.status == "PENDING"
            await db.execute(
                update(ApprovalRequest)
                .where(ApprovalRequest.id == int(approval_id))
                .values(status="APPROVED")
            )
            await db.commit()
            with pytest.raises(ConflictError):
                await service._transition_status(
                    db,
                    loaded,
                    from_statuses=("PENDING",),
                    new_status="REJECTED",
                    conflict_message="审批单已处理，不能重复决策",
                )
            await db.rollback()
        async with open_bypass_session() as db:
            row = await db.get(ApprovalRequest, int(approval_id))
            assert row is not None and row.status == "APPROVED"
    finally:
        async with open_bypass_session() as db:
            if approval_id is not None:
                await db.execute(delete(ApprovalRequest).where(ApprovalRequest.id == approval_id))
            await db.commit()
        await _purge_users([requester_id] if requester_id is not None else [])
        await _purge_audits_after(max_audit)


# --------------------------------------------------------------------------- #
# R1-A03
# --------------------------------------------------------------------------- #
async def test_r1_a03_bulk_domain_roles_close_approvals_and_revoke_invites() -> None:
    sfx = uuid.uuid4().hex[:6]
    username = f"r1a03_dom_{sfx}"
    max_audit = await _max_audit_id()
    user_id: int | None = None
    approval_ids: list[int] = []
    invite_ids: list[int] = []
    try:
        async with open_bypass_session() as db:
            domain = await _domain(db, "ask-bill")
            viewer = await _role(db, "DOMAIN_VIEWER")
            qa_lead = await _role(db, "DOMAIN_QA_LEAD")
            owner = await _role(db, "DOMAIN_OWNER")
            user = await _make_user(db, username)
            user_id = int(user.id)
            domain_id, viewer_id, qa_lead_id, owner_id = (
                int(domain.id),
                int(viewer.id),
                int(qa_lead.id),
                int(owner.id),
            )
            # 1) JOIN_DOMAIN 在途申请
            join_req = _approval_row(
                requested_by_id=user_id,
                requested_by_name=user.username,
                domain_id=domain_id,
                kind="JOIN_DOMAIN",
                detail={"requested_role_id": viewer_id, "requested_role_code": "DOMAIN_VIEWER"},
            )
            db.add(join_req)
            await db.commit()
            approval_ids.append(int(join_req.id))

        async with _client() as client:
            admin = await _admin_headers(client)

            # 直接一键设置域角色（DOMAIN_VIEWER）：JOIN_DOMAIN 自动 APPROVED
            resp = await client.put(
                f"/users/{user_id}/domain-roles",
                headers=admin,
                json={"assignments": [{"domain_id": domain_id, "role_id": viewer_id}]},
            )
            assert resp.status_code == 200, resp.text
            async with open_bypass_session() as db:
                assert (await db.get(ApprovalRequest, approval_ids[0])).status == "APPROVED"
                assert (
                    await db.scalar(
                        select(DomainMember.id).where(
                            DomainMember.domain_id == domain_id,
                            DomainMember.user_id == user_id,
                        )
                    )
                    is not None
                )
                # 准备历史邀请码（当前用户作为域成员签发）
                raw1 = "A03" + secrets.token_hex(4).upper()
                inv1 = ProjectInvite(
                    target_type="DOMAIN",
                    domain_id=domain_id,
                    role_id=viewer_id,
                    code_prefix=raw1[:4],
                    code_hash=hash_invite_code(raw1),
                    max_uses=1,
                    used_count=0,
                    created_by=user_id,
                )
                # 2) UPGRADE_DOMAIN_ROLE 在途申请（DOMAIN_VIEWER -> DOMAIN_QA_LEAD）
                upgrade_req = _approval_row(
                    requested_by_id=user_id,
                    requested_by_name=username,
                    domain_id=domain_id,
                    kind="UPGRADE_DOMAIN_ROLE",
                    detail={
                        "requested_role_id": qa_lead_id,
                        "requested_role_code": "DOMAIN_QA_LEAD",
                    },
                )
                db.add_all([inv1, upgrade_req])
                await db.commit()
                invite_ids.append(int(inv1.id))
                approval_ids.append(int(upgrade_req.id))

            # R2-A07 / R2-D02：纯升权（DOMAIN_VIEWER → DOMAIN_QA_LEAD）不吊销历史邀请码，
            # 仅 UPGRADE 自动 APPROVED；后续移除成员才吊销其签发的邀请码。
            resp = await client.put(
                f"/users/{user_id}/domain-roles",
                headers=admin,
                json={"assignments": [{"domain_id": domain_id, "role_id": qa_lead_id}]},
            )
            assert resp.status_code == 200, resp.text
            async with open_bypass_session() as db:
                assert (await db.get(ApprovalRequest, approval_ids[1])).status == "APPROVED"
                inv1 = await db.get(ProjectInvite, invite_ids[0])
                assert inv1 is not None and inv1.revoked_at is None

                raw2 = "A03" + secrets.token_hex(4).upper()
                inv2 = ProjectInvite(
                    target_type="DOMAIN",
                    domain_id=domain_id,
                    role_id=qa_lead_id,
                    code_prefix=raw2[:4],
                    code_hash=hash_invite_code(raw2),
                    max_uses=1,
                    used_count=0,
                    created_by=user_id,
                )
                remove_req = _approval_row(
                    requested_by_id=user_id,
                    requested_by_name=username,
                    domain_id=domain_id,
                    kind="UPGRADE_DOMAIN_ROLE",
                    detail={
                        "requested_role_id": owner_id,
                        "requested_role_code": "DOMAIN_OWNER",
                    },
                )
                db.add_all([inv2, remove_req])
                await db.commit()
                invite_ids.append(int(inv2.id))
                approval_ids.append(int(remove_req.id))

            # 移除成员：在途审批置 STALE，两张历史邀请码均吊销
            resp = await client.put(
                f"/users/{user_id}/domain-roles",
                headers=admin,
                json={"assignments": []},
            )
            assert resp.status_code == 200, resp.text
            async with open_bypass_session() as db:
                assert (await db.get(ApprovalRequest, approval_ids[2])).status == "STALE"
                inv1 = await db.get(ProjectInvite, invite_ids[0])
                assert inv1 is not None and inv1.revoked_at is not None
                inv2 = await db.get(ProjectInvite, invite_ids[1])
                assert inv2 is not None and inv2.revoked_at is not None
                assert (
                    await db.scalar(
                        select(DomainMember.id).where(
                            DomainMember.domain_id == domain_id,
                            DomainMember.user_id == user_id,
                        )
                    )
                    is None
                )
                # 提交后通知自动完结结果
                events = (
                    await db.execute(
                        select(NotificationEvent.event_type).where(
                            NotificationEvent.resource_type == "approval_request",
                            NotificationEvent.resource_id.in_(
                                [str(item) for item in approval_ids]
                            ),
                        )
                    )
                ).scalars().all()
                assert "approval.approved" in events
                assert "approval.stale" in events
    finally:
        async with open_bypass_session() as db:
            if approval_ids:
                await db.execute(
                    delete(ApprovalRequest).where(ApprovalRequest.id.in_(approval_ids))
                )
            if invite_ids:
                await db.execute(
                    delete(ProjectInvite).where(ProjectInvite.id.in_(invite_ids))
                )
            if user_id is not None:
                await db.execute(delete(DomainMember).where(DomainMember.user_id == user_id))
                await db.execute(delete(ProjectMember).where(ProjectMember.user_id == user_id))
                await db.execute(delete(SysApiToken).where(SysApiToken.user_id == user_id))
                await db.execute(delete(SysUser).where(SysUser.id == user_id))
            await db.commit()
        await _purge_notifications_for_approvals(approval_ids)
        await _purge_audits_after(max_audit)


# --------------------------------------------------------------------------- #
# R1-A04
# --------------------------------------------------------------------------- #
async def test_r1_a04_all_pat_kinds_hide_system_admin_from_me_and_block_platform_api() -> None:
    sfx = uuid.uuid4().hex[:8]
    username = f"r1a04_admin_{sfx}"
    max_audit = await _max_audit_id()
    user_id: int | None = None
    token_ids: list[int] = []
    try:
        async with open_bypass_session() as db:
            dev = await _project(db, "ask-bill-dev")
            account = await _make_user(
                db,
                username,
                platform_roles=("SYSTEM_ADMIN",),
                project_memberships=(("ask-bill-dev", "PROJECT_OWNER"),),
            )
            raw_project = "ae_pat_" + secrets.token_urlsafe(24)
            raw_user = "ae_pat_" + secrets.token_urlsafe(24)
            raw_global = "ae_adm_" + secrets.token_urlsafe(24)
            tokens = [
                SysApiToken(
                    user_id=int(account.id),
                    project_id=int(dev.id),
                    name="r1a04-project",
                    token_prefix=raw_project[:16],
                    token_hash=hash_api_token(raw_project),
                    scopes=["case:read"],
                    scope_type="PROJECT",
                ),
                SysApiToken(
                    user_id=int(account.id),
                    project_id=None,
                    name="r1a04-user",
                    token_prefix=raw_user[:16],
                    token_hash=hash_api_token(raw_user),
                    scopes=["case:read"],
                    scope_type="USER",
                    allowed_project_ids=[int(dev.id)],
                ),
                SysApiToken(
                    user_id=int(account.id),
                    project_id=None,
                    name="r1a04-global",
                    token_prefix=raw_global[:16],
                    token_hash=hash_api_token(raw_global),
                    scopes=["case:read"],
                    scope_type="GLOBAL",
                ),
            ]
            db.add_all(tokens)
            await db.commit()
            user_id = int(account.id)
            token_ids = [int(item.id) for item in tokens]

        async with _client() as client:
            for label, raw in (
                ("PROJECT", raw_project),
                ("USER", raw_user),
                ("GLOBAL", raw_global),
            ):
                headers = {"Authorization": f"Bearer {raw}"}
                if label == "PROJECT":
                    headers["X-Project-Id"] = str(int(dev.id))
                me = await client.get("/auth/me", headers=headers)
                assert me.status_code == 200, (label, me.text)
                body = me.json()
                assert "SYSTEM_ADMIN" not in body["roles"], (label, body)
                assert body["roles"] == [], (label, body)
                assert body["role"] == "PAT", (label, body)
                denied = await client.get("/users", headers=headers)
                assert denied.status_code == 403, (label, denied.text)
    finally:
        if token_ids:
            async with open_bypass_session() as db:
                await db.execute(delete(SysApiToken).where(SysApiToken.id.in_(token_ids)))
                await db.commit()
        await _purge_users([user_id] if user_id is not None else [])
        await _purge_audits_after(max_audit)


# --------------------------------------------------------------------------- #
# R1-A05
# --------------------------------------------------------------------------- #
async def test_r1_a05_cross_project_token_gets_uniform_403_before_status_or_kind() -> None:
    sfx = uuid.uuid4().hex[:8]
    owner_name = f"r1a05_owner_{sfx}"
    requester_name = f"r1a05_req_{sfx}"
    max_audit = await _max_audit_id()
    user_ids: list[int] = []
    token_id: int | None = None
    approval_ids: list[int] = []
    try:
        async with open_bypass_session() as db:
            dev = await _project(db, "ask-bill-dev")
            qa = await _project(db, "ask-bill-qa")
            owner = await _make_user(
                db,
                owner_name,
                project_memberships=(
                    ("ask-bill-dev", "PROJECT_OWNER"),
                    ("ask-bill-qa", "PROJECT_OWNER"),
                ),
            )
            requester = await _make_user(db, requester_name)
            user_ids = [int(owner.id), int(requester.id)]
            raw = "ae_pat_" + secrets.token_urlsafe(24)
            token = SysApiToken(
                user_id=int(owner.id),
                project_id=int(dev.id),
                name="r1a05-locked-dev",
                token_prefix=raw[:16],
                token_hash=hash_api_token(raw),
                scopes=["case_flow:promote_approve"],
                scope_type="PROJECT",
            )
            db.add(token)
            rows = [
                _approval_row(
                    requested_by_id=int(requester.id),
                    requested_by_name=requester.username,
                    project_id=int(qa.id),
                    domain_id=int(qa.domain_id),
                    status="PENDING",
                ),
                _approval_row(
                    requested_by_id=int(requester.id),
                    requested_by_name=requester.username,
                    project_id=int(qa.id),
                    domain_id=int(qa.domain_id),
                    status="APPROVED",
                ),
                _approval_row(
                    requested_by_id=int(owner.id),
                    requested_by_name=owner.username,
                    project_id=int(qa.id),
                    domain_id=int(qa.domain_id),
                    status="PENDING",
                ),
                _approval_row(
                    requested_by_id=int(owner.id),
                    requested_by_name=owner.username,
                    project_id=int(qa.id),
                    domain_id=int(qa.domain_id),
                    status="APPROVED",
                ),
            ]
            db.add_all(rows)
            await db.commit()
            token_id = int(token.id)
            approval_ids = [int(row.id) for row in rows]
            pending_other, terminal_other, own_pending, own_approved = approval_ids

        async with _client() as client:
            headers = {"Authorization": f"Bearer {raw}"}
            checks = [
                await client.get(f"/approvals/{terminal_other}", headers=headers),
                await client.post(
                    f"/approvals/{terminal_other}/reject",
                    headers=headers,
                    json={"comment": "cross"},
                ),
                await client.post(
                    f"/approvals/{terminal_other}/approve",
                    headers=headers,
                    json={"comment": "cross"},
                ),
                await client.post(
                    f"/approvals/{pending_other}/request-changes",
                    headers=headers,
                    json={"comment": "cross"},
                ),
                await client.get(
                    f"/approvals/{pending_other}/evidence-trace", headers=headers
                ),
                await client.post(
                    f"/approvals/{own_pending}/withdraw", headers=headers
                ),
                await client.post(
                    f"/approvals/{own_approved}/resubmit", headers=headers
                ),
            ]
            for resp in checks:
                assert resp.status_code == 403, resp.text
                assert resp.json()["code"] == "APPROVAL_PROJECT_LOCKED", resp.text

        async with open_bypass_session() as db:
            statuses = {
                int(row.id): row.status
                for row in (
                    await db.execute(
                        select(ApprovalRequest).where(
                            ApprovalRequest.id.in_(approval_ids)
                        )
                    )
                ).scalars()
            }
            assert statuses[terminal_other] == "APPROVED"
            assert statuses[pending_other] == "PENDING"
            assert statuses[own_pending] == "PENDING"
            assert statuses[own_approved] == "APPROVED"
    finally:
        async with open_bypass_session() as db:
            if approval_ids:
                await db.execute(
                    delete(ApprovalRequest).where(ApprovalRequest.id.in_(approval_ids))
                )
            if token_id is not None:
                await db.execute(delete(SysApiToken).where(SysApiToken.id == token_id))
            await db.commit()
        await _purge_users(user_ids)
        await _purge_audits_after(max_audit)


# --------------------------------------------------------------------------- #
# R1-A06
# --------------------------------------------------------------------------- #
async def test_r1_a06_summary_outgoing_pending_respects_token_scope() -> None:
    sfx = uuid.uuid4().hex[:8]
    username = f"r1a06_user_{sfx}"
    max_audit = await _max_audit_id()
    user_id: int | None = None
    token_ids: list[int] = []
    approval_ids: list[int] = []
    try:
        async with open_bypass_session() as db:
            dev = await _project(db, "ask-bill-dev")
            qa = await _project(db, "ask-bill-qa")
            account = await _make_user(
                db,
                username,
                project_memberships=(
                    ("ask-bill-dev", "PROJECT_OWNER"),
                    ("ask-bill-qa", "PROJECT_OWNER"),
                ),
            )
            user_id = int(account.id)
            raw_project = "ae_pat_" + secrets.token_urlsafe(24)
            raw_user = "ae_pat_" + secrets.token_urlsafe(24)
            tokens = [
                SysApiToken(
                    user_id=user_id,
                    project_id=int(dev.id),
                    name="r1a06-project",
                    token_prefix=raw_project[:16],
                    token_hash=hash_api_token(raw_project),
                    scopes=["case:read"],
                    scope_type="PROJECT",
                ),
                SysApiToken(
                    user_id=user_id,
                    project_id=None,
                    name="r1a06-user",
                    token_prefix=raw_user[:16],
                    token_hash=hash_api_token(raw_user),
                    scopes=["case:read"],
                    scope_type="USER",
                    allowed_project_ids=[int(dev.id)],
                ),
            ]
            rows = [
                _approval_row(
                    requested_by_id=user_id,
                    requested_by_name=username,
                    project_id=int(qa.id),
                    domain_id=int(qa.domain_id),
                    status="PENDING",
                ),
                _approval_row(
                    requested_by_id=user_id,
                    requested_by_name=username,
                    project_id=int(dev.id),
                    domain_id=int(dev.domain_id),
                    status="PENDING",
                ),
            ]
            db.add_all([*tokens, *rows])
            await db.commit()
            token_ids = [int(item.id) for item in tokens]
            approval_ids = [int(item.id) for item in rows]
            other_id, own_id = approval_ids
            dev_id = int(dev.id)

        async with _client() as client:
            for label, raw in (("PROJECT", raw_project), ("USER", raw_user)):
                headers = {
                    "Authorization": f"Bearer {raw}",
                    "X-Project-Id": str(dev_id),
                }
                summary = await client.get("/approvals/summary", headers=headers)
                assert summary.status_code == 200, (label, summary.text)
                listed = await client.get(
                    "/approvals",
                    headers=headers,
                    params={"box": "outgoing", "page_size": 100},
                )
                assert listed.status_code == 200, (label, listed.text)
                body = listed.json()
                ids = {int(item["id"]) for item in body["items"]}
                assert own_id in ids and other_id not in ids, (label, ids)
                assert body["total"] == 1, (label, body)
                assert summary.json()["outgoing_pending"] == body["total"], (
                    label,
                    summary.json(),
                    body,
                )
    finally:
        async with open_bypass_session() as db:
            if approval_ids:
                await db.execute(
                    delete(ApprovalRequest).where(ApprovalRequest.id.in_(approval_ids))
                )
            if token_ids:
                await db.execute(delete(SysApiToken).where(SysApiToken.id.in_(token_ids)))
            await db.commit()
        await _purge_users([user_id] if user_id is not None else [])
        await _purge_audits_after(max_audit)


# --------------------------------------------------------------------------- #
# R1-A07
# --------------------------------------------------------------------------- #
async def test_r1_a07_inherited_members_never_report_can_manage_for_viewer() -> None:
    sfx = uuid.uuid4().hex[:6]
    viewer_name = f"r1a07_viewer_{sfx}"
    inherited_name = f"r1a07_inherited_{sfx}"
    max_audit = await _max_audit_id()
    user_ids: list[int] = []
    try:
        async with open_bypass_session() as db:
            dev = await _project(db, "ask-bill-dev")
            viewer = await _make_user(
                db,
                viewer_name,
                project_memberships=(("ask-bill-dev", "PROJECT_VIEWER"),),
            )
            inherited = await _make_user(
                db,
                inherited_name,
                domain_memberships=(("ask-bill", "DOMAIN_VIEWER"),),
            )
            user_ids = [int(viewer.id), int(inherited.id)]
            dev_id = int(dev.id)
            await db.commit()

        async with _client() as client:
            _, headers = await _login(client, viewer_name)
            resp = await client.get(
                f"/workspaces/projects/{dev_id}/members", headers=headers
            )
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert body["inherited_members"], "应包含域继承成员"
            inherited_rows = [
                item
                for item in body["inherited_members"]
                if int(item["user_id"]) == int(user_ids[1])
            ]
            assert inherited_rows
            assert all(item["can_manage"] is False for item in body["direct_members"])
            assert all(
                item["can_manage"] is False for item in body["inherited_members"]
            )
    finally:
        await _purge_users(user_ids)
        await _purge_audits_after(max_audit)


# --------------------------------------------------------------------------- #
# R1-D01
# --------------------------------------------------------------------------- #
async def test_r1_d01_optional_project_strict_header_validation() -> None:
    sfx = uuid.uuid4().hex[:6]
    founder_name = f"r1d01_founder_{sfx}"
    max_audit = await _max_audit_id()
    founder_id: int | None = None
    approval_ids: list[int] = []
    try:
        async with open_bypass_session() as db:
            plan_qa = await _project(db, "ask-plan-qa")
            founder = await _make_user(db, founder_name)
            founder_id = int(founder.id)
            unauthorized_project_id = int(plan_qa.id)
            await db.commit()

        async with _client() as client:
            _, headers = await _login(client, founder_name)
            # 1) 未传项目头：免项目类型 DOMAIN_REGISTRATION 正常提交
            resp = await client.post(
                "/approvals",
                headers=headers,
                json={
                    "kind": "DOMAIN_REGISTRATION",
                    "domain_code": f"r1d01-{sfx}",
                    "domain_name": "R1D01 缺失项目头",
                    "stages": ["DEV"],
                },
            )
            assert resp.status_code == 200, resp.text
            approval_ids.extend(int(item["id"]) for item in resp.json()["created"])

            # 2) 空白项目头等价缺失
            resp = await client.post(
                "/approvals",
                headers={**headers, "X-Project-Id": ""},
                json={
                    "kind": "DOMAIN_REGISTRATION",
                    "domain_code": f"r1d01b-{sfx}",
                    "domain_name": "R1D01 空白项目头",
                    "stages": ["DEV"],
                },
            )
            assert resp.status_code == 200, resp.text
            approval_ids.extend(int(item["id"]) for item in resp.json()["created"])

            # 3) 显式非法 / 不存在 / 无权项目头：严格 400/403/404，绝不吞掉返回 None
            invalid_headers = [
                {**headers, "X-Project-Id": "not-a-number"},
                {**headers, "X-Project-Id": "99999999"},
                {**headers, "X-Project-Id": str(unauthorized_project_id)},
            ]
            for bad_headers in invalid_headers:
                bad = await client.post(
                    "/approvals",
                    headers=bad_headers,
                    json={
                        "kind": "DOMAIN_REGISTRATION",
                        "domain_code": f"r1d01x-{uuid.uuid4().hex[:6]}",
                        "domain_name": "R1D01 非法项目头",
                        "stages": ["DEV"],
                    },
                )
                assert bad.status_code in (400, 403, 404), bad.text

        async with open_bypass_session() as db:
            rows = (
                await db.execute(
                    select(ApprovalRequest).where(
                        ApprovalRequest.requested_by_id == founder_id
                    )
                )
            ).scalars().all()
            assert sorted(row.id for row in rows) == sorted(approval_ids)
    finally:
        async with open_bypass_session() as db:
            if approval_ids:
                await db.execute(
                    delete(ApprovalRequest).where(ApprovalRequest.id.in_(approval_ids))
                )
            await db.commit()
        await _purge_notifications_for_approvals(approval_ids)
        await _purge_users([founder_id] if founder_id is not None else [])
        await _purge_audits_after(max_audit)


async def test_r1_d01_pat_explicit_invalid_project_header_never_falls_back_to_lock() -> None:
    sfx = uuid.uuid4().hex[:8]
    username = f"r1d01_pat_{sfx}"
    max_audit = await _max_audit_id()
    user_id: int | None = None
    token_id: int | None = None
    try:
        async with open_bypass_session() as db:
            dev = await _project(db, "ask-bill-dev")
            viewer = await _role(db, "PROJECT_VIEWER")
            account = await _make_user(
                db,
                username,
                project_memberships=(("ask-bill-dev", "PROJECT_OWNER"),),
            )
            user_id = int(account.id)
            raw = "ae_pat_" + secrets.token_urlsafe(24)
            token = SysApiToken(
                user_id=user_id,
                project_id=int(dev.id),
                name="r1d01-locked-dev",
                token_prefix=raw[:16],
                token_hash=hash_api_token(raw),
                scopes=["case:read"],
                scope_type="PROJECT",
            )
            db.add(token)
            await db.commit()
            token_id = int(token.id)
            dev_id, viewer_id = int(dev.id), int(viewer.id)

        async with _client() as client:
            bad = await client.post(
                "/approvals",
                headers={
                    "Authorization": f"Bearer {raw}",
                    "X-Project-Id": "99999999",
                },
                json={
                    "kind": "JOIN_PROJECT",
                    "project_id": dev_id,
                    "requested_role_id": viewer_id,
                },
            )
            assert bad.status_code in (400, 403, 404), bad.text
    finally:
        async with open_bypass_session() as db:
            if token_id is not None:
                await db.execute(delete(SysApiToken).where(SysApiToken.id == token_id))
            await db.commit()
        await _purge_users([user_id] if user_id is not None else [])
        await _purge_audits_after(max_audit)


# --------------------------------------------------------------------------- #
# R1-D02
# --------------------------------------------------------------------------- #
async def test_r1_d02_withdraw_is_requester_only_and_admin_uses_reject() -> None:
    sfx = uuid.uuid4().hex[:8]
    requester_name = f"r1d02_req_{sfx}"
    max_audit = await _max_audit_id()
    requester_id: int | None = None
    approval_ids: list[int] = []
    try:
        async with open_bypass_session() as db:
            dev = await _project(db, "ask-bill-dev")
            viewer = await _role(db, "PROJECT_VIEWER")
            requester = await _make_user(db, requester_name)
            requester_id = int(requester.id)
            rows = [
                _approval_row(
                    requested_by_id=requester_id,
                    requested_by_name=requester_name,
                    project_id=int(dev.id),
                    domain_id=int(dev.domain_id),
                    detail={"requested_role_id": int(viewer.id)},
                ),
                _approval_row(
                    requested_by_id=requester_id,
                    requested_by_name=requester_name,
                    project_id=int(dev.id),
                    domain_id=int(dev.domain_id),
                    detail={"requested_role_id": int(viewer.id)},
                ),
            ]
            db.add_all(rows)
            await db.commit()
            approval_ids = [int(row.id) for row in rows]
            admin_reject_id, requester_withdraw_id = approval_ids

        async with _client() as client:
            admin = await _admin_headers(client)
            _, requester_headers = await _login(client, requester_name)

            # 管理员可查看但不能看到 withdraw 动作
            admin_detail = await client.get(
                f"/approvals/{admin_reject_id}", headers=admin
            )
            assert admin_detail.status_code == 200, admin_detail.text
            assert "withdraw" not in admin_detail.json()["actions"]

            # 管理员代撤被拒绝（R1-D02 收紧），状态保持 PENDING
            denied = await client.post(
                f"/approvals/{admin_reject_id}/withdraw", headers=admin
            )
            assert denied.status_code == 403, denied.text
            assert denied.json()["code"] == "FORBIDDEN"
            async with open_bypass_session() as db:
                row = await db.get(ApprovalRequest, admin_reject_id)
                assert row is not None and row.status == "PENDING"

            # 管理员按契约走 reject（原因必填）
            rejected = await client.post(
                f"/approvals/{admin_reject_id}/reject",
                headers=admin,
                json={"comment": "管理员驳回"},
            )
            assert rejected.status_code == 200, rejected.text
            assert rejected.json()["status"] == "REJECTED"

            # 申请人本人可撤回，且详情动作包含 withdraw
            own_detail = await client.get(
                f"/approvals/{requester_withdraw_id}", headers=requester_headers
            )
            assert own_detail.status_code == 200, own_detail.text
            assert "withdraw" in own_detail.json()["actions"]
            withdrawn = await client.post(
                f"/approvals/{requester_withdraw_id}/withdraw",
                headers=requester_headers,
            )
            assert withdrawn.status_code == 200, withdrawn.text
            assert withdrawn.json()["status"] == "WITHDRAWN"

            async with open_bypass_session() as db:
                rows = {
                    int(row.id): row.status
                    for row in (
                        await db.execute(
                            select(ApprovalRequest).where(
                                ApprovalRequest.id.in_(approval_ids)
                            )
                        )
                    ).scalars()
                }
                assert rows[admin_reject_id] == "REJECTED"
                assert rows[requester_withdraw_id] == "WITHDRAWN"
                withdrawn_audits = (
                    await db.execute(
                        select(SysAuditLog).where(
                            SysAuditLog.action == "approval.withdrawn",
                            SysAuditLog.resource_id == str(admin_reject_id),
                        )
                    )
                ).scalars().all()
                assert withdrawn_audits == []
    finally:
        async with open_bypass_session() as db:
            if approval_ids:
                await db.execute(
                    delete(ApprovalRequest).where(ApprovalRequest.id.in_(approval_ids))
                )
            await db.commit()
        await _purge_notifications_for_approvals(approval_ids)
        await _purge_users([requester_id] if requester_id is not None else [])
        await _purge_audits_after(max_audit)
