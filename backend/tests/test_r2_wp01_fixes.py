"""R2-WP01 回归：认证/PAT/RBAC 生命周期级联与审批 RLS 闭环。

覆盖 R2-A01 / A02 / A03 / A04 / A05 / A06 / A07 / A08 / A09 与 R2-D01 / D02 / D03 / D04。
全部用例标记 ``postgres_rls``：不设 ``DEFAULT_PROJECT_CODE``，验证真实 RLS 下无默认项目上下文。
"""

from __future__ import annotations

import secrets
import uuid
from datetime import datetime, timedelta

import httpx
import pytest
from sqlalchemy import delete, func, select
from test_rbac_and_onboarding import (
    PASSWORD,
    _domain,
    _login,
    _make_user,
    _project,
    _role,
)

from agent_eval.core.asset_scope import can_manage_domain_assets
from agent_eval.core.config import settings
from agent_eval.core.context import CurrentUser
from agent_eval.core.security import hash_api_token
from agent_eval.db.base import now
from agent_eval.db.session import open_bypass_session
from agent_eval.main import app
from agent_eval.models.approval import ApprovalRequest
from agent_eval.models.notification import NotificationDelivery, NotificationEvent
from agent_eval.models.user import SysAuditLog, SysUser
from agent_eval.models.workspace import (
    AgentDomain,
    DomainMember,
    Project,
    ProjectInvite,
    ProjectMember,
    SysApiToken,
)
from agent_eval.services.approvals import ApprovalService
from agent_eval.services.auth.service import MAX_FAILED_LOGINS, register_user

pytestmark = [pytest.mark.asyncio, pytest.mark.postgres_rls]
BASE = "http://t/api/v1"


# --------------------------------------------------------------------------- #
# 辅助
# --------------------------------------------------------------------------- #
async def _admin_headers(client: httpx.AsyncClient) -> dict:
    resp = await client.post(
        "/auth/login",
        json={
            "username": settings.admin_username,
            "password": settings.admin_password,
        },
    )
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE)


async def _max_audit_id() -> int:
    async with open_bypass_session() as db:
        return int((await db.scalar(select(func.max(SysAuditLog.id)))) or 0)


async def _purge_audits_after(max_id: int) -> None:
    async with open_bypass_session() as db:
        await db.execute(delete(SysAuditLog).where(SysAuditLog.id > int(max_id)))
        await db.commit()


async def _cleanup_users(user_ids: list[int]) -> None:
    if not user_ids:
        return
    async with open_bypass_session() as db:
        await db.execute(
            delete(NotificationDelivery).where(
                NotificationDelivery.user_id.in_(user_ids)
            )
        )
        await db.execute(
            delete(ProjectInvite).where(ProjectInvite.created_by.in_(user_ids))
        )
        await db.execute(
            delete(ApprovalRequest).where(
                ApprovalRequest.requested_by_id.in_(user_ids)
            )
        )
        await db.execute(
            delete(SysApiToken).where(SysApiToken.user_id.in_(user_ids))
        )
        await db.execute(
            delete(DomainMember).where(DomainMember.user_id.in_(user_ids))
        )
        await db.execute(
            delete(ProjectMember).where(ProjectMember.user_id.in_(user_ids))
        )
        await db.execute(delete(SysAuditLog).where(SysAuditLog.actor_id.in_(user_ids)))
        await db.execute(delete(SysUser).where(SysUser.id.in_(user_ids)))
        await db.commit()


def _approval_row(
    *,
    requested_by_id: int,
    requested_by_name: str,
    kind: str = "JOIN_PROJECT",
    status: str = "PENDING",
    project_id: int | None = None,
    domain_id: int | None = None,
    detail: dict | None = None,
) -> ApprovalRequest:
    target_scope = (
        "DOMAIN" if domain_id is not None and kind in {"JOIN_DOMAIN", "UPGRADE_DOMAIN_ROLE"}
        else ("PROJECT" if project_id is not None else "PLATFORM")
    )
    return ApprovalRequest(
        kind=kind,
        category="ACCESS",
        status=status,
        target_scope=target_scope,
        source_domain_id=domain_id,
        target_domain_id=domain_id,
        source_project_id=project_id,
        target_project_id=project_id,
        resource_type=(
            "domain_member"
            if kind in {"JOIN_DOMAIN", "UPGRADE_DOMAIN_ROLE"}
            else "project_member"
        ),
        resource_code=f"R2WP01-{uuid.uuid4().hex[:8]}",
        title=f"R2-WP01 {kind} {status}",
        requested_by_id=requested_by_id,
        requested_by_name=requested_by_name,
        detail_json=detail or {},
        dedupe_key=f"R2-WP01:{uuid.uuid4().hex}",
    )


async def _create_project_pat(
    db,
    *,
    user_id: int,
    project_id: int,
    scopes: list[str],
    prefix: str = "ae_pat_",
) -> tuple[SysApiToken, str]:
    raw = prefix + secrets.token_urlsafe(24)
    token = SysApiToken(
        user_id=user_id,
        project_id=project_id,
        name=f"r2wp01-{uuid.uuid4().hex[:6]}",
        token_prefix=raw[:16],
        token_hash=hash_api_token(raw),
        scopes=scopes,
        scope_type="PROJECT",
        expires_at=now() + timedelta(days=1),
    )
    db.add(token)
    await db.flush()
    return token, raw


# --------------------------------------------------------------------------- #
# R2-A01 / R3-A14 / R3-D02：受限 PAT 下载票据（零提权 + 吊销立即失效）
# --------------------------------------------------------------------------- #
async def test_r2_a01_download_ticket_rejects_pats_but_allows_jwt() -> None:
    sfx = uuid.uuid4().hex[:6]
    max_audit = await _max_audit_id()
    user_id: int | None = None
    try:
        async with open_bypass_session() as db:
            dev = await _project(db, "ask-bill-dev")
            user = await _make_user(
                db,
                f"r2a01_{sfx}",
                project_memberships=(("ask-bill-dev", "PROJECT_OWNER"),),
            )
            user_id = int(user.id)
            await db.commit()
            dev_id = int(dev.id)
        async with _client() as client:
            admin = await _admin_headers(client)
            _, user_headers = await _login(client, f"r2a01_{sfx}")
            headers = {**user_headers, "X-Project-Id": str(dev_id)}
            issued = await client.post(
                "/auth/tokens",
                headers=user_headers,
                json={
                    "name": "r2a01-pat",
                    "scopes": ["case:read"],
                    "scope_type": "PROJECT",
                    "project_id": dev_id,
                    "expires_in_days": 1,
                },
            )
            assert issued.status_code == 201, issued.text
            pat = issued.json()["token"]
            pat_id = int(issued.json()["id"])
            resp = await client.post(
                "/auth/download-ticket",
                headers={**headers, "Authorization": f"Bearer {pat}"},
            )
            assert resp.status_code == 200, resp.text
            restricted_ticket = resp.json()["ticket"]

            # ① 零提权：仅持 case:read 的 PAT 换票后访问 /cases/export 仍 403
            denied = await client.get(
                "/cases/export?ticket=" + restricted_ticket
            )
            assert denied.status_code == 403, denied.text

            # /auth/ws-ticket 保持对 PAT 返回 403 不变
            ws_resp = await client.post(
                "/auth/ws-ticket",
                headers={**headers, "Authorization": f"Bearer {pat}"},
            )
            assert ws_resp.status_code == 403, ws_resp.text
            assert ws_resp.json()["code"] == "PAT_WS_TICKET_UNSUPPORTED"

            # ② 吊销 PAT 后原下载票据立即 401
            revoked = await client.delete(
                f"/auth/tokens/{pat_id}", headers=user_headers
            )
            assert revoked.status_code == 200, revoked.text
            stale = await client.get("/cases/export?ticket=" + restricted_ticket)
            assert stale.status_code == 401, stale.text

            # 具备导出权限的 PAT 可签发并兑换导出票据（真实 200）
            export_pat_resp = await client.post(
                "/auth/tokens",
                headers=user_headers,
                json={
                    "name": "r2a01-export-pat",
                    "scopes": ["case:read", "case:export"],
                    "scope_type": "PROJECT",
                    "project_id": dev_id,
                    "expires_in_days": 1,
                },
            )
            assert export_pat_resp.status_code == 201, export_pat_resp.text
            export_pat = export_pat_resp.json()["token"]
            ticket_resp = await client.post(
                "/auth/download-ticket",
                headers={**headers, "Authorization": f"Bearer {export_pat}"},
            )
            assert ticket_resp.status_code == 200, ticket_resp.text
            exported = await client.get(
                "/cases/export?ticket=" + ticket_resp.json()["ticket"]
            )
            assert exported.status_code == 200, exported.text

            adm = await client.post(
                "/auth/tokens",
                headers=admin,
                json={
                    "name": "r2a01-global",
                    "scopes": ["case:read", "case:export"],
                    "scope_type": "GLOBAL",
                    "expires_in_days": 1,
                },
            )
            assert adm.status_code == 201, adm.text
            global_pat = adm.json()["token"]
            resp = await client.post(
                "/auth/download-ticket",
                headers={
                    "Authorization": f"Bearer {global_pat}",
                    "X-Project-Id": str(dev_id),
                },
            )
            assert resp.status_code == 200, resp.text
            global_exported = await client.get(
                "/cases/export?ticket=" + resp.json()["ticket"]
            )
            assert global_exported.status_code == 200, global_exported.text

            # JWT 登录态仍可签发下载票据并兑换导出接口
            resp = await client.post(
                "/auth/download-ticket",
                headers={**admin, "X-Project-Id": str(dev_id)},
            )
            assert resp.status_code == 200, resp.text
            ticket = resp.json()["ticket"]
            exported = await client.get(
                "/cases/export?ticket=" + ticket
            )
            assert exported.status_code == 200, exported.text
    finally:
        if user_id is not None:
            await _cleanup_users([user_id])
        await _purge_audits_after(max_audit)


# --------------------------------------------------------------------------- #
# R2-A02
# --------------------------------------------------------------------------- #
async def test_r2_a02_complete_pending_access_approvals_without_project_context() -> None:
    sfx = uuid.uuid4().hex[:6]
    max_audit = await _max_audit_id()
    user_id: int | None = None
    approval_ids: list[int] = []
    try:
        async with open_bypass_session() as db:
            domain = await _domain(db, "ask-bill")
            viewer = await _role(db, "DOMAIN_VIEWER")
            user = await _make_user(db, f"r2a02_{sfx}")
            user_id = int(user.id)
            row = _approval_row(
                requested_by_id=user_id,
                requested_by_name=user.username,
                kind="JOIN_DOMAIN",
                domain_id=int(domain.id),
                detail={
                    "requested_role_id": int(viewer.id),
                    "requested_role_code": viewer.code,
                },
            )
            db.add(row)
            await db.commit()
            approval_ids.append(int(row.id))
            domain_id, viewer_id = int(domain.id), int(viewer.id)
        async with _client() as client:
            admin = await _admin_headers(client)
            resp = await client.put(
                f"/users/{user_id}/domain-roles",
                headers=admin,
                json={
                    "assignments": [{"domain_id": domain_id, "role_id": viewer_id}]
                },
            )
            assert resp.status_code == 200, resp.text
        async with open_bypass_session() as db:
            row = await db.get(ApprovalRequest, approval_ids[0])
            assert row is not None and row.status == "APPROVED"
            audit = await db.scalar(
                select(SysAuditLog).where(
                    SysAuditLog.resource == "approval_request",
                    SysAuditLog.resource_id == str(approval_ids[0]),
                    SysAuditLog.action == "approval.approved",
                )
            )
            assert audit is not None
    finally:
        if user_id is not None:
            await _cleanup_users([user_id])
        await _purge_audits_after(max_audit)


# --------------------------------------------------------------------------- #
# R2-A03 + R2-D03（用户停用/锁定/自动锁定永久撤回凭据）
# --------------------------------------------------------------------------- #
async def test_r2_a03_user_disable_lock_and_auto_lock_permanently_revoke_credentials() -> None:
    sfx = uuid.uuid4().hex[:6]
    max_audit = await _max_audit_id()
    user_id: int | None = None
    invite_ids: list[int] = []
    try:
        async with open_bypass_session() as db:
            dev = await _project(db, "ask-bill-dev")
            viewer = await _role(db, "PROJECT_VIEWER")
            user = await _make_user(
                db,
                f"r2a03_{sfx}",
                project_memberships=(("ask-bill-dev", "PROJECT_OWNER"),),
            )
            user_id = int(user.id)
            token, raw_pat = await _create_project_pat(
                db, user_id=user_id, project_id=int(dev.id), scopes=["case:read"]
            )
            raw_invite = "R2A03" + secrets.token_hex(4).upper()
            from agent_eval.services.workspaces.onboarding import hash_invite_code

            invite = ProjectInvite(
                target_type="PROJECT",
                project_id=int(dev.id),
                role_id=int(viewer.id),
                code_prefix=raw_invite[:4],
                code_hash=hash_invite_code(raw_invite),
                max_uses=1,
                used_count=0,
                created_by=user_id,
            )
            db.add(invite)
            await db.commit()
            invite_ids.append(int(invite.id))
            dev_id = int(dev.id)
            token_id = int(token.id)
        async with _client() as client:
            admin = await _admin_headers(client)
            # 初始 JWT + PAT 均可用
            _, jwt_headers = await _login(client, f"r2a03_{sfx}")
            pat_headers = {
                "Authorization": f"Bearer {raw_pat}",
                "X-Project-Id": str(dev_id),
            }
            assert (await client.get("/auth/me", headers=pat_headers)).status_code == 200
            # 管理员禁用：同事务吊销 PAT + 邀请码 + 递增 token_version
            resp = await client.patch(
                f"/users/{user_id}", headers=admin, json={"status": "DISABLED"}
            )
            assert resp.status_code == 200, resp.text
            async with open_bypass_session() as db:
                db_user = await db.get(SysUser, user_id)
                assert db_user is not None and db_user.token_version == 2
                assert (await db.get(SysApiToken, token_id)).revoked_at is not None
                assert (await db.get(ProjectInvite, invite_ids[0])).revoked_at is not None
            assert (await client.get("/auth/me", headers=pat_headers)).status_code == 401
            assert (await client.get("/auth/me", headers=jwt_headers)).status_code == 401
            # 重新启用不复活旧 JWT / 旧 PAT
            resp = await client.patch(
                f"/users/{user_id}", headers=admin, json={"status": "ACTIVE"}
            )
            assert resp.status_code == 200, resp.text
            assert (await client.get("/auth/me", headers=pat_headers)).status_code == 401
            assert (await client.get("/auth/me", headers=jwt_headers)).status_code == 401

            # 重新登录后签发新 PAT；管理员 LOCKED 同样递增 token_version 并永久吊销
            _, jwt2 = await _login(client, f"r2a03_{sfx}")
            issued = await client.post(
                "/auth/tokens",
                headers=jwt2,
                json={
                    "name": "lock-pat",
                    "scopes": ["case:read"],
                    "scope_type": "PROJECT",
                    "project_id": dev_id,
                    "expires_in_days": 1,
                },
            )
            assert issued.status_code == 201, issued.text
            pat2 = issued.json()["token"]
            pat2_id = int(issued.json()["id"])
            resp = await client.patch(
                f"/users/{user_id}", headers=admin, json={"status": "LOCKED"}
            )
            assert resp.status_code == 200, resp.text
            async with open_bypass_session() as db:
                db_user = await db.get(SysUser, user_id)
                assert db_user is not None and db_user.token_version == 3
                assert (await db.get(SysApiToken, pat2_id)).revoked_at is not None
            assert (
                await client.get(
                    "/auth/me",
                    headers={
                        "Authorization": f"Bearer {pat2}",
                        "X-Project-Id": str(dev_id),
                    },
                )
            ).status_code == 401
            assert (await client.get("/auth/me", headers=jwt2)).status_code == 401

            # 自动锁定：连续失败达到阈值 → token_version 递增 + 全部 PAT / 邀请码永久吊销
            resp = await client.patch(
                f"/users/{user_id}", headers=admin, json={"status": "ACTIVE"}
            )
            assert resp.status_code == 200, resp.text
            _, jwt3 = await _login(client, f"r2a03_{sfx}")
            issued3 = await client.post(
                "/auth/tokens",
                headers=jwt3,
                json={
                    "name": "auto-lock-pat",
                    "scopes": ["case:read"],
                    "scope_type": "PROJECT",
                    "project_id": dev_id,
                    "expires_in_days": 1,
                },
            )
            assert issued3.status_code == 201, issued3.text
            pat3 = issued3.json()["token"]
            pat3_id = int(issued3.json()["id"])
            async with open_bypass_session() as db:
                db_user = await db.get(SysUser, user_id)
                assert db_user is not None
                db_user.failed_login_count = MAX_FAILED_LOGINS - 1
                await db.commit()
            bad = await client.post(
                "/auth/login",
                json={"username": f"r2a03_{sfx}", "password": "wrong-password"},
            )
            assert bad.status_code == 401, bad.text
            async with open_bypass_session() as db:
                db_user = await db.get(SysUser, user_id)
                assert db_user is not None
                assert db_user.status == "LOCKED"
                assert db_user.token_version == 4
                assert (await db.get(SysApiToken, pat3_id)).revoked_at is not None
                # 到期自动恢复后旧 JWT / PAT 也不得复活
                db_user.locked_until = datetime.now() - timedelta(minutes=1)
                await db.commit()
            relogin = await client.post(
                "/auth/login",
                json={"username": f"r2a03_{sfx}", "password": PASSWORD},
            )
            assert relogin.status_code == 200, relogin.text
            assert (
                await client.get(
                    "/auth/me",
                    headers={
                        "Authorization": f"Bearer {pat3}",
                        "X-Project-Id": str(dev_id),
                    },
                )
            ).status_code == 401
            assert (await client.get("/auth/me", headers=jwt3)).status_code == 401
    finally:
        if user_id is not None:
            await _cleanup_users([user_id])
        await _purge_audits_after(max_audit)


# --------------------------------------------------------------------------- #
# R2-D03（项目 / 业务域停用级联）
# --------------------------------------------------------------------------- #
async def test_r2_d03_project_and_domain_deactivation_cascade() -> None:
    sfx = uuid.uuid4().hex[:6]
    max_audit = await _max_audit_id()
    user_ids: list[int] = []
    domain_ids: list[int] = []
    project_ids: list[int] = []
    try:
        async with open_bypass_session() as db:
            owner = await _role(db, "PROJECT_OWNER")
            viewer = await _role(db, "PROJECT_VIEWER")
            user = await _make_user(db, f"r2d03_{sfx}")
            user_id = int(user.id)
            user_ids.append(user_id)
            d1 = AgentDomain(code=f"r2d03-proj-{sfx}", name="D03 项目停用域", is_active=True)
            db.add(d1)
            await db.flush()
            domain_ids.append(int(d1.id))
            p1 = Project(
                domain_id=int(d1.id),
                code=f"r2d03-proj-{sfx}-dev",
                name="D03 停用项目",
                stage="DEV",
                is_active=True,
            )
            db.add(p1)
            await db.flush()
            project_ids.append(int(p1.id))
            db.add(ProjectMember(project_id=int(p1.id), user_id=user_id, role_id=int(owner.id)))
            tok1, raw1 = await _create_project_pat(
                db, user_id=user_id, project_id=int(p1.id), scopes=["case:read"]
            )
            inv1 = ProjectInvite(
                target_type="PROJECT",
                project_id=int(p1.id),
                role_id=int(viewer.id),
                code_prefix="D03A",
                code_hash=hash_api_token(f"inv1-{sfx}"),
                max_uses=1,
                used_count=0,
                created_by=user_id,
            )
            ap1 = _approval_row(
                requested_by_id=user_id,
                requested_by_name=user.username,
                kind="JOIN_PROJECT",
                project_id=int(p1.id),
                detail={"requested_role_id": int(viewer.id)},
            )
            d2 = AgentDomain(code=f"r2d03-dom-{sfx}", name="D03 域停用域", is_active=True)
            db.add(d2)
            await db.flush()
            domain_ids.append(int(d2.id))
            p2 = Project(
                domain_id=int(d2.id),
                code=f"r2d03-dom-{sfx}-dev",
                name="D03 域停用项目",
                stage="DEV",
                is_active=True,
            )
            db.add(p2)
            await db.flush()
            project_ids.append(int(p2.id))
            db.add(ProjectMember(project_id=int(p2.id), user_id=user_id, role_id=int(owner.id)))
            tok2, raw2 = await _create_project_pat(
                db, user_id=user_id, project_id=int(p2.id), scopes=["case:read"]
            )
            inv2_dom = ProjectInvite(
                target_type="DOMAIN",
                domain_id=int(d2.id),
                role_id=int(viewer.id),
                code_prefix="D03B",
                code_hash=hash_api_token(f"inv2d-{sfx}"),
                max_uses=1,
                used_count=0,
                created_by=user_id,
            )
            inv2_proj = ProjectInvite(
                target_type="PROJECT",
                project_id=int(p2.id),
                role_id=int(viewer.id),
                code_prefix="D03C",
                code_hash=hash_api_token(f"inv2p-{sfx}"),
                max_uses=1,
                used_count=0,
                created_by=user_id,
            )
            ap2_dom = _approval_row(
                requested_by_id=user_id,
                requested_by_name=user.username,
                kind="JOIN_DOMAIN",
                domain_id=int(d2.id),
                detail={"requested_role_id": int(viewer.id)},
            )
            ap2_proj = _approval_row(
                requested_by_id=user_id,
                requested_by_name=user.username,
                kind="JOIN_PROJECT",
                status="CHANGES_REQUESTED",
                project_id=int(p2.id),
                detail={"requested_role_id": int(viewer.id)},
            )
            db.add_all([inv1, ap1, inv2_dom, inv2_proj, ap2_dom, ap2_proj])
            await db.commit()
            ids = {
                "p1": int(p1.id),
                "d2": int(d2.id),
                "p2": int(p2.id),
                "tok1": int(tok1.id),
                "tok2": int(tok2.id),
                "inv1": int(inv1.id),
                "inv2_dom": int(inv2_dom.id),
                "inv2_proj": int(inv2_proj.id),
                "ap1": int(ap1.id),
                "ap2_dom": int(ap2_dom.id),
                "ap2_proj": int(ap2_proj.id),
            }
        async with _client() as client:
            admin = await _admin_headers(client)
            resp = await client.patch(
                f"/workspaces/projects/{ids['p1']}",
                headers=admin,
                json={"is_active": False},
            )
            assert resp.status_code == 200, resp.text
            async with open_bypass_session() as db:
                assert (await db.get(SysApiToken, ids["tok1"])).revoked_at is not None
                assert (await db.get(ProjectInvite, ids["inv1"])).revoked_at is not None
                assert (await db.get(ApprovalRequest, ids["ap1"])).status == "STALE"
                audit = await db.scalar(
                    select(SysAuditLog).where(
                        SysAuditLog.action == "project.update",
                        SysAuditLog.resource_id == str(ids["p1"]),
                    )
                )
                assert audit is not None
                assert audit.detail["before"]["is_active"] is True
                assert audit.detail["after"]["is_active"] is False
            # 重新启用不复活旧 PAT
            resp = await client.patch(
                f"/workspaces/projects/{ids['p1']}",
                headers=admin,
                json={"is_active": True},
            )
            assert resp.status_code == 200, resp.text
            assert (
                await client.get(
                    "/auth/me",
                    headers={
                        "Authorization": f"Bearer {raw1}",
                        "X-Project-Id": str(ids["p1"]),
                    },
                )
            ).status_code == 401

            resp = await client.patch(
                f"/workspaces/domains/{ids['d2']}",
                headers=admin,
                json={"is_active": False},
            )
            assert resp.status_code == 200, resp.text
            async with open_bypass_session() as db:
                assert (await db.get(SysApiToken, ids["tok2"])).revoked_at is not None
                assert (await db.get(ProjectInvite, ids["inv2_dom"])).revoked_at is not None
                assert (await db.get(ProjectInvite, ids["inv2_proj"])).revoked_at is not None
                assert (await db.get(ApprovalRequest, ids["ap2_dom"])).status == "STALE"
                assert (await db.get(ApprovalRequest, ids["ap2_proj"])).status == "STALE"
                audit = await db.scalar(
                    select(SysAuditLog).where(
                        SysAuditLog.action == "domain.update",
                        SysAuditLog.resource_id == str(ids["d2"]),
                    )
                )
                assert audit is not None
                assert audit.detail["before"]["is_active"] is True
                assert audit.detail["after"]["is_active"] is False
            assert (
                await client.get(
                    "/auth/me",
                    headers={
                        "Authorization": f"Bearer {raw2}",
                        "X-Project-Id": str(ids["p2"]),
                    },
                )
            ).status_code == 401
    finally:
        async with open_bypass_session() as db:
            if project_ids:
                await db.execute(
                    delete(NotificationDelivery).where(
                        NotificationDelivery.event_id.in_(
                            select(NotificationEvent.id).where(
                                NotificationEvent.project_id.in_(project_ids)
                            )
                        )
                    )
                )
                await db.execute(
                    delete(NotificationEvent).where(
                        NotificationEvent.project_id.in_(project_ids)
                    )
                )
            if user_ids:
                await db.execute(
                    delete(ApprovalRequest).where(
                        ApprovalRequest.requested_by_id.in_(user_ids)
                    )
                )
                await db.execute(
                    delete(ProjectInvite).where(ProjectInvite.created_by.in_(user_ids))
                )
                await db.execute(
                    delete(SysApiToken).where(SysApiToken.user_id.in_(user_ids))
                )
                await db.execute(
                    delete(ProjectMember).where(ProjectMember.user_id.in_(user_ids))
                )
            if project_ids:
                await db.execute(delete(Project).where(Project.id.in_(project_ids)))
            if domain_ids:
                await db.execute(
                    delete(DomainMember).where(DomainMember.domain_id.in_(domain_ids))
                )
                await db.execute(delete(AgentDomain).where(AgentDomain.id.in_(domain_ids)))
            if user_ids:
                await db.execute(delete(SysUser).where(SysUser.id.in_(user_ids)))
            await db.commit()
        await _purge_audits_after(max_audit)


# --------------------------------------------------------------------------- #
# R2-A04
# --------------------------------------------------------------------------- #
async def test_r2_a04_notification_deliveries_enforces_pat_project_lock() -> None:
    sfx = uuid.uuid4().hex[:6]
    max_audit = await _max_audit_id()
    user_id: int | None = None
    event_ids: list[int] = []
    try:
        async with open_bypass_session() as db:
            dev = await _project(db, "ask-bill-dev")
            qa = await _project(db, "ask-bill-qa")
            user = await _make_user(
                db,
                f"r2a04_{sfx}",
                project_memberships=(("ask-bill-dev", "PROJECT_OWNER"),),
            )
            user_id = int(user.id)
            _, raw_pat = await _create_project_pat(
                db,
                user_id=user_id,
                project_id=int(dev.id),
                scopes=["notification:read"],
            )
            ev_dev = NotificationEvent(
                event_uid=f"r2a04-{sfx}-dev",
                event_type="task.completed",
                category="TASK",
                project_id=int(dev.id),
                project_code=dev.code,
                title=f"DEV only {sfx}",
                message="dev message",
                owner_user_id=user_id,
            )
            ev_other = NotificationEvent(
                event_uid=f"r2a04-{sfx}-qa",
                event_type="task.completed",
                category="TASK",
                project_id=int(qa.id),
                project_code=qa.code,
                title=f"QA secret {sfx}",
                message="qa secret payload",
                owner_user_id=user_id,
            )
            db.add_all([ev_dev, ev_other])
            await db.flush()
            event_ids.extend([int(ev_dev.id), int(ev_other.id)])
            for event in (ev_dev, ev_other):
                for kind in ("INBOX", "WEBSOCKET", "EXTERNAL"):
                    db.add(
                        NotificationDelivery(
                            event_id=int(event.id),
                            user_id=user_id,
                            delivery_kind=kind,
                            status="PENDING",
                        )
                    )
            await db.commit()
            dev_id = int(dev.id)
        async with _client() as client:
            headers = {
                "Authorization": f"Bearer {raw_pat}",
                "X-Project-Id": str(dev_id),
            }
            for kind in ("INBOX", "WEBSOCKET", "EXTERNAL"):
                resp = await client.get(
                    "/notifications/deliveries",
                    headers=headers,
                    params={"delivery_kind": kind},
                )
                assert resp.status_code == 200, resp.text
                body = resp.json()
                assert body["total"] == 1, (kind, body)
                assert len(body["items"]) == 1
                assert body["items"][0]["project_id"] == dev_id
                assert body["items"][0]["delivery_kind"] == kind
            # delivery_kind 枚举收敛：未知类型 422
            bad = await client.get(
                "/notifications/deliveries",
                headers=headers,
                params={"delivery_kind": "UNKNOWN"},
            )
            assert bad.status_code == 422, bad.text
            # 收件箱与投递记录项目隔离口径一致
            inbox = await client.get("/notifications", headers=headers)
            assert inbox.status_code == 200, inbox.text
            assert all(item["project_id"] == dev_id for item in inbox.json()["items"])
    finally:
        async with open_bypass_session() as db:
            if event_ids:
                await db.execute(
                    delete(NotificationDelivery).where(
                        NotificationDelivery.event_id.in_(event_ids)
                    )
                )
                await db.execute(
                    delete(NotificationEvent).where(NotificationEvent.id.in_(event_ids))
                )
                await db.commit()
        if user_id is not None:
            await _cleanup_users([user_id])
        await _purge_audits_after(max_audit)


# --------------------------------------------------------------------------- #
# R2-A05
# --------------------------------------------------------------------------- #
async def test_r2_a05_global_admin_token_domain_scopes_and_approvals() -> None:
    sfx = uuid.uuid4().hex[:6]
    max_audit = await _max_audit_id()
    user_ids: list[int] = []
    approval_ids: list[int] = []
    token_ids: list[int] = []
    try:
        async with open_bypass_session() as db:
            domain = await _domain(db, "ask-bill")
            viewer = await _role(db, "DOMAIN_VIEWER")
            applicant = await _make_user(db, f"r2a05_app_{sfx}")
            user_id = int(applicant.id)
            user_ids.append(user_id)
            row = _approval_row(
                requested_by_id=user_id,
                requested_by_name=applicant.username,
                kind="JOIN_DOMAIN",
                domain_id=int(domain.id),
                detail={
                    "requested_role_id": int(viewer.id),
                    "requested_role_code": viewer.code,
                },
            )
            db.add(row)
            await db.commit()
            approval_ids.append(int(row.id))
            domain_id = int(domain.id)
            admin_id = int(
                await db.scalar(
                    select(SysUser.id).where(SysUser.username == settings.admin_username)
                )
            )
        async with _client() as client:
            admin = await _admin_headers(client)
            full = await client.post(
                "/auth/tokens",
                headers=admin,
                json={
                    "name": "r2a05-full",
                    "scopes": ["domain:manage", "domain:members:manage"],
                    "scope_type": "GLOBAL",
                    "expires_in_days": 1,
                },
            )
            assert full.status_code == 201, full.text
            token_ids.append(int(full.json()["id"]))
            full_token = full.json()["token"]
            limited = await client.post(
                "/auth/tokens",
                headers=admin,
                json={
                    "name": "r2a05-read",
                    "scopes": ["domain:read"],
                    "scope_type": "GLOBAL",
                    "expires_in_days": 1,
                },
            )
            assert limited.status_code == 201, limited.text
            token_ids.append(int(limited.json()["id"]))
            limited_token = limited.json()["token"]
            none_domain = await client.post(
                "/auth/tokens",
                headers=admin,
                json={
                    "name": "r2a05-no-domain",
                    "scopes": ["user:read"],
                    "scope_type": "GLOBAL",
                    "expires_in_days": 1,
                },
            )
            assert none_domain.status_code == 201, none_domain.text
            token_ids.append(int(none_domain.json()["id"]))
            none_token = none_domain.json()["token"]

            full_h = {"Authorization": f"Bearer {full_token}"}
            limit_h = {"Authorization": f"Bearer {limited_token}"}
            none_h = {"Authorization": f"Bearer {none_token}"}
            resp = await client.get(
                f"/workspaces/domains/{domain_id}/members", headers=full_h
            )
            assert resp.status_code == 200, resp.text
            resp = await client.get(
                f"/workspaces/domains/{domain_id}/member-candidates",
                headers=full_h,
                params={"keyword": sfx},
            )
            assert resp.status_code == 200, resp.text
            resp = await client.get(
                f"/workspaces/domains/{domain_id}/members", headers=limit_h
            )
            assert resp.status_code == 200, resp.text
            resp = await client.get(
                f"/workspaces/domains/{domain_id}/member-candidates",
                headers=limit_h,
                params={"keyword": sfx},
            )
            assert resp.status_code == 403, resp.text
            resp = await client.get(
                f"/workspaces/domains/{domain_id}/members", headers=none_h
            )
            assert resp.status_code == 403, resp.text

            # 有 domain:members:manage scope 的 GLOBAL 令牌可查看并批准 JOIN_DOMAIN
            resp = await client.get(
                f"/approvals/{approval_ids[0]}", headers=full_h
            )
            assert resp.status_code == 200, resp.text
            resp = await client.get(
                f"/approvals/{approval_ids[0]}", headers=limit_h
            )
            assert resp.status_code == 403, resp.text
            resp = await client.post(
                f"/approvals/{approval_ids[0]}/approve",
                headers=full_h,
                json={"comment": "global token approve"},
            )
            assert resp.status_code == 200, resp.text
            assert resp.json()["status"] == "APPROVED"
        async with open_bypass_session() as db:
            member = await db.scalar(
                select(DomainMember).where(
                    DomainMember.domain_id == domain_id,
                    DomainMember.user_id == user_id,
                )
            )
            assert member is not None
            # can_manage_domain_assets 按 domain:asset_write scope 收敛
            asset_yes = CurrentUser(
                id=admin_id,
                username="global-token",
                display_name="global-token",
                roles=frozenset(),
                permissions=frozenset(),
                is_admin=True,
                token_scopes=frozenset({"domain:asset_write"}),
                is_pat=True,
                is_global_admin_token=True,
            )
            asset_no = CurrentUser(
                id=admin_id,
                username="global-token",
                display_name="global-token",
                roles=frozenset(),
                permissions=frozenset(),
                is_admin=True,
                token_scopes=frozenset({"domain:read"}),
                is_pat=True,
                is_global_admin_token=True,
            )
            project_pat = CurrentUser(
                id=admin_id,
                username="project-token",
                display_name="project-token",
                roles=frozenset(),
                permissions=frozenset(),
                is_admin=False,
                token_scopes=frozenset({"domain:asset_write"}),
                is_pat=True,
            )
            assert await can_manage_domain_assets(db, asset_yes, domain_id) is True
            assert await can_manage_domain_assets(db, asset_no, domain_id) is False
            assert await can_manage_domain_assets(db, project_pat, domain_id) is False
            # ASSET_PUBLISH 审批 can_review 同样按 domain:asset_write scope 收敛
            svc = ApprovalService()
            asset_row = ApprovalRequest(
                kind="ASSET_PUBLISH",
                category="ASSET",
                status="PENDING",
                target_scope="DOMAIN",
                target_domain_id=domain_id,
                title="R2-A05 ASSET",
            )
            assert await svc.can_review(db, asset_row, asset_yes) is True
            assert await svc.can_review(db, asset_row, asset_no) is False
            assert await svc.can_review(db, asset_row, project_pat) is False
    finally:
        async with open_bypass_session() as db:
            if approval_ids:
                await db.execute(
                    delete(ApprovalRequest).where(ApprovalRequest.id.in_(approval_ids))
                )
            if user_ids:
                await db.execute(
                    delete(DomainMember).where(DomainMember.user_id.in_(user_ids))
                )
            if token_ids:
                await db.execute(delete(SysApiToken).where(SysApiToken.id.in_(token_ids)))
            if user_ids:
                await db.execute(delete(SysUser).where(SysUser.id.in_(user_ids)))
            await db.commit()
        await _purge_audits_after(max_audit)


# --------------------------------------------------------------------------- #
# R2-A06
# --------------------------------------------------------------------------- #
async def test_r2_a06_real_registration_approval_closed_without_project_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "registration_mode", "APPROVAL")
    sfx = uuid.uuid4().hex[:6]
    max_audit = await _max_audit_id()
    user_ids: list[int] = []
    approval_ids: list[int] = []
    try:
        async with open_bypass_session() as db:
            user_a, _, pending_a = await register_user(
                db,
                username=f"r2a06a_{sfx}",
                display_name="R2A06 A",
                email=None,
                phone=None,
                password=PASSWORD,
                invite_code=None,
            )
            assert pending_a is True
            user_b, _, pending_b = await register_user(
                db,
                username=f"r2a06b_{sfx}",
                display_name="R2A06 B",
                email=None,
                phone=None,
                password=PASSWORD,
                invite_code=None,
            )
            assert pending_b is True
            uid_a, uid_b = int(user_a.id), int(user_b.id)
            user_ids.extend([uid_a, uid_b])
            rows = (
                await db.execute(
                    select(ApprovalRequest).where(
                        ApprovalRequest.kind == "USER_REGISTRATION",
                        ApprovalRequest.resource_id.in_([uid_a, uid_b]),
                        ApprovalRequest.status == "PENDING",
                    )
                )
            ).scalars().all()
            assert len(rows) == 2
            approval_ids.extend(int(item.id) for item in rows)
        async with _client() as client:
            admin = await _admin_headers(client)
            resp = await client.patch(
                f"/users/{uid_a}", headers=admin, json={"status": "ACTIVE"}
            )
            assert resp.status_code == 200, resp.text
            resp = await client.patch(
                f"/users/{uid_b}", headers=admin, json={"status": "DISABLED"}
            )
            assert resp.status_code == 200, resp.text
            # 已自动收口的注册审批单不能再被正式审批（409）
            for approval_id in approval_ids:
                late = await client.post(
                    f"/approvals/{approval_id}/approve",
                    headers=admin,
                    json={"comment": "late"},
                )
                assert late.status_code == 409, late.text
        async with open_bypass_session() as db:
            rows = (
                await db.execute(
                    select(ApprovalRequest).where(
                        ApprovalRequest.id.in_(approval_ids)
                    )
                )
            ).scalars().all()
            by_resource = {int(row.resource_id): row for row in rows}
            assert by_resource[uid_a].status == "APPROVED"
            assert by_resource[uid_b].status == "REJECTED"
            assert by_resource[uid_a].review_comment
            assert by_resource[uid_b].review_comment
            for approval_id, action in (
                (int(by_resource[uid_a].id), "approval.approved"),
                (int(by_resource[uid_b].id), "approval.rejected"),
            ):
                count = int(
                    await db.scalar(
                        select(func.count(SysAuditLog.id)).where(
                            SysAuditLog.resource == "approval_request",
                            SysAuditLog.resource_id == str(approval_id),
                            SysAuditLog.action == action,
                        )
                    )
                    or 0
                )
                assert count == 1
    finally:
        async with open_bypass_session() as db:
            if approval_ids:
                await db.execute(
                    delete(ApprovalRequest).where(ApprovalRequest.id.in_(approval_ids))
                )
            if user_ids:
                await db.execute(delete(SysUser).where(SysUser.id.in_(user_ids)))
            await db.commit()
        await _purge_audits_after(max_audit)


# --------------------------------------------------------------------------- #
# R2-A07 + R2-D02
# --------------------------------------------------------------------------- #
async def test_r2_a07_d02_permission_snapshot_controls_token_version_and_invites() -> None:
    sfx = uuid.uuid4().hex[:6]
    max_audit = await _max_audit_id()
    user_id: int | None = None
    invite_ids: list[int] = []
    try:
        async with open_bypass_session() as db:
            domain = await _domain(db, "ask-bill")
            viewer = await _role(db, "DOMAIN_VIEWER")
            qa_lead = await _role(db, "DOMAIN_QA_LEAD")
            owner = await _role(db, "DOMAIN_OWNER")
            user = await _make_user(
                db,
                f"r2a07_{sfx}",
                domain_memberships=(("ask-bill", "DOMAIN_VIEWER"),),
            )
            user_id = int(user.id)
            raw_inv = "R2A07" + secrets.token_hex(4).upper()
            from agent_eval.services.workspaces.onboarding import hash_invite_code

            inv = ProjectInvite(
                target_type="DOMAIN",
                domain_id=int(domain.id),
                role_id=int(viewer.id),
                code_prefix=raw_inv[:4],
                code_hash=hash_invite_code(raw_inv),
                max_uses=1,
                used_count=0,
                created_by=user_id,
            )
            db.add(inv)
            await db.commit()
            invite_ids.append(int(inv.id))
            domain_id, viewer_id, qa_lead_id, owner_id = (
                int(domain.id),
                int(viewer.id),
                int(qa_lead.id),
                int(owner.id),
            )
            member = await db.scalar(
                select(DomainMember).where(
                    DomainMember.domain_id == domain_id,
                    DomainMember.user_id == user_id,
                )
            )
            member_id = int(member.id) if member is not None else None
        async with _client() as client:
            admin = await _admin_headers(client)
            _, jwt_headers = await _login(client, f"r2a07_{sfx}")
            # 纯升权：旧 JWT 200、token_version 不递增、邀请码不吊销
            resp = await client.put(
                f"/users/{user_id}/domain-roles",
                headers=admin,
                json={
                    "assignments": [
                        {"domain_id": domain_id, "role_id": qa_lead_id}
                    ]
                },
            )
            assert resp.status_code == 200, resp.text
            async with open_bypass_session() as db:
                assert (await db.get(SysUser, user_id)).token_version == 1
                assert (await db.get(ProjectInvite, invite_ids[0])).revoked_at is None
            assert (await client.get("/auth/me", headers=jwt_headers)).status_code == 200
            ws = await client.get("/workspaces/my", headers=jwt_headers)
            assert ws.status_code == 200, ws.text
            role_codes = {d["domain_role"] for d in ws.json()["domains"]}
            assert "DOMAIN_QA_LEAD" in role_codes
            # 重复提交相同域角色：不递增、不吊销
            resp = await client.put(
                f"/users/{user_id}/domain-roles",
                headers=admin,
                json={
                    "assignments": [
                        {"domain_id": domain_id, "role_id": qa_lead_id}
                    ]
                },
            )
            assert resp.status_code == 200, resp.text
            async with open_bypass_session() as db:
                assert (await db.get(SysUser, user_id)).token_version == 1
                assert (await db.get(ProjectInvite, invite_ids[0])).revoked_at is None
            # 单条 PATCH 纯升权（QA_LEAD → OWNER）同样不递增、不吊销
            resp = await client.patch(
                f"/workspaces/domains/{domain_id}/members/{member_id}",
                headers=admin,
                json={"role_id": owner_id},
            )
            assert resp.status_code == 200, resp.text
            async with open_bypass_session() as db:
                assert (await db.get(SysUser, user_id)).token_version == 1
                assert (await db.get(ProjectInvite, invite_ids[0])).revoked_at is None
            assert (await client.get("/auth/me", headers=jwt_headers)).status_code == 200
            # 单条 PATCH 降权（OWNER → VIEWER）：递增 token_version、吊销邀请码、旧 JWT 401
            resp = await client.patch(
                f"/workspaces/domains/{domain_id}/members/{member_id}",
                headers=admin,
                json={"role_id": viewer_id},
            )
            assert resp.status_code == 200, resp.text
            async with open_bypass_session() as db:
                assert (await db.get(SysUser, user_id)).token_version == 2
                assert (await db.get(ProjectInvite, invite_ids[0])).revoked_at is not None
            assert (await client.get("/auth/me", headers=jwt_headers)).status_code == 401
    finally:
        if user_id is not None:
            await _cleanup_users([user_id])
        await _purge_audits_after(max_audit)


# --------------------------------------------------------------------------- #
# R2-A08
# --------------------------------------------------------------------------- #
async def test_r2_a08_batch_domain_roles_only_close_changed_or_added_domains() -> None:
    sfx = uuid.uuid4().hex[:6]
    max_audit = await _max_audit_id()
    user_id: int | None = None
    approval_ids: list[int] = []
    temp_domain_id: int | None = None
    try:
        async with open_bypass_session() as db:
            bill = await _domain(db, "ask-bill")
            viewer = await _role(db, "DOMAIN_VIEWER")
            qa_lead = await _role(db, "DOMAIN_QA_LEAD")
            user = await _make_user(
                db,
                f"r2a08_{sfx}",
                domain_memberships=(("ask-bill", "DOMAIN_VIEWER"),),
            )
            user_id = int(user.id)
            temp_domain = AgentDomain(
                code=f"r2a08-{sfx}", name="R2A08 temp domain", is_active=True
            )
            db.add(temp_domain)
            await db.flush()
            temp_domain_id = int(temp_domain.id)
            upgrade = _approval_row(
                requested_by_id=user_id,
                requested_by_name=user.username,
                kind="UPGRADE_DOMAIN_ROLE",
                domain_id=int(bill.id),
                status="PENDING",
                detail={
                    "requested_role_id": int(qa_lead.id),
                    "requested_role_code": qa_lead.code,
                },
            )
            join_new = _approval_row(
                requested_by_id=user_id,
                requested_by_name=user.username,
                kind="JOIN_DOMAIN",
                domain_id=int(temp_domain.id),
                status="PENDING",
                detail={
                    "requested_role_id": int(viewer.id),
                    "requested_role_code": viewer.code,
                },
            )
            db.add_all([upgrade, join_new])
            await db.commit()
            approval_ids.extend([int(upgrade.id), int(join_new.id)])
            bill_id, viewer_id = int(bill.id), int(viewer.id)
        async with _client() as client:
            admin = await _admin_headers(client)
            resp = await client.put(
                f"/users/{user_id}/domain-roles",
                headers=admin,
                json={
                    "assignments": [
                        {"domain_id": bill_id, "role_id": viewer_id},
                        {"domain_id": temp_domain_id, "role_id": viewer_id},
                    ]
                },
            )
            assert resp.status_code == 200, resp.text
            async with open_bypass_session() as db:
                # 未变更域 ask-bill 的在途升级单不得被误置 STALE
                assert (await db.get(ApprovalRequest, approval_ids[0])).status == "PENDING"
                # 新增域 temp 的在途 JOIN 审批自动 APPROVED
                assert (await db.get(ApprovalRequest, approval_ids[1])).status == "APPROVED"
                assert (await db.get(SysUser, user_id)).token_version == 1
    finally:
        async with open_bypass_session() as db:
            if approval_ids:
                await db.execute(
                    delete(ApprovalRequest).where(ApprovalRequest.id.in_(approval_ids))
                )
            if temp_domain_id is not None:
                await db.execute(
                    delete(DomainMember).where(DomainMember.domain_id == temp_domain_id)
                )
                await db.execute(delete(AgentDomain).where(AgentDomain.id == temp_domain_id))
            await db.commit()
        if user_id is not None:
            await _cleanup_users([user_id])
        await _purge_audits_after(max_audit)


# --------------------------------------------------------------------------- #
# R2-A09
# --------------------------------------------------------------------------- #
async def test_r2_a09_domain_and_project_governance_audit_logs() -> None:
    sfx = uuid.uuid4().hex[:6]
    max_audit = await _max_audit_id()
    created_domains: list[int] = []
    created_projects: list[int] = []
    try:
        async with _client() as client:
            admin = await _admin_headers(client)
            headers = {**admin, "User-Agent": "r2-a09-ua"}
            domain_code = f"r2a09-{sfx}"
            resp = await client.post(
                "/workspaces/domains",
                headers=headers,
                json={
                    "code": domain_code,
                    "name": "R2A09 审计域",
                    "description": "before-desc",
                    "provision_default_projects": False,
                },
            )
            assert resp.status_code == 201, resp.text
            domain_id = int(resp.json()["domain"]["id"])
            created_domains.append(domain_id)
            resp = await client.patch(
                f"/workspaces/domains/{domain_id}",
                headers=headers,
                json={"name": "R2A09 审计域改名", "description": "after-desc"},
            )
            assert resp.status_code == 200, resp.text
            project_code = f"r2a09-{sfx}-dev"
            resp = await client.post(
                "/workspaces/projects",
                headers=headers,
                json={
                    "domain_id": domain_id,
                    "code": project_code,
                    "name": "R2A09 审计项目",
                    "stage": "DEV",
                    "description": "proj-before",
                },
            )
            assert resp.status_code == 201, resp.text
            project_id = int(resp.json()["id"])
            created_projects.append(project_id)
            resp = await client.patch(
                f"/workspaces/projects/{project_id}",
                headers=headers,
                json={"name": "R2A09 审计项目改名", "description": "proj-after"},
            )
            assert resp.status_code == 200, resp.text
        async with open_bypass_session() as db:
            rows = (
                await db.execute(
                    select(SysAuditLog)
                    .where(
                        SysAuditLog.action.in_(
                            [
                                "domain.create",
                                "domain.update",
                                "project.create",
                                "project.update",
                            ]
                        ),
                        SysAuditLog.id > max_audit,
                        # 通用声明式审计中间件也会对同一路径写一条 resource_id="-" 的摘要，
                        # 这里只断言本 WP 显式补全的带资源 ID 前后值审计行。
                        SysAuditLog.resource_id.in_(
                            [str(domain_id), str(project_id)]
                        ),
                    )
                    .order_by(SysAuditLog.id)
                )
            ).scalars().all()
            by_action = {row.action: row for row in rows}
            assert set(by_action) == {
                "domain.create",
                "domain.update",
                "project.create",
                "project.update",
            }
            assert str(by_action["domain.create"].resource_id) == str(domain_id)
            assert by_action["domain.create"].detail["after"]["name"] == "R2A09 审计域"
            assert by_action["domain.update"].detail["before"]["name"] == "R2A09 审计域"
            assert by_action["domain.update"].detail["after"]["name"] == "R2A09 审计域改名"
            assert by_action["domain.update"].user_agent == "r2-a09-ua"
            assert by_action["domain.update"].method == "PATCH"
            assert by_action["domain.update"].path.endswith(
                f"/workspaces/domains/{domain_id}"
            )
            assert str(by_action["project.create"].resource_id) == str(project_id)
            assert by_action["project.create"].detail["after"]["code"] == project_code
            assert by_action["project.update"].detail["before"]["name"] == "R2A09 审计项目"
            assert (
                by_action["project.update"].detail["after"]["name"]
                == "R2A09 审计项目改名"
            )
    finally:
        async with open_bypass_session() as db:
            if created_projects:
                await db.execute(delete(Project).where(Project.id.in_(created_projects)))
            if created_domains:
                await db.execute(
                    delete(DomainMember).where(
                        DomainMember.domain_id.in_(created_domains)
                    )
                )
                await db.execute(
                    delete(AgentDomain).where(AgentDomain.id.in_(created_domains))
                )
            await db.commit()
        await _purge_audits_after(max_audit)


# --------------------------------------------------------------------------- #
# R2-D01 + R2-D04
# --------------------------------------------------------------------------- #
async def test_r2_d01_resubmit_requester_only_and_d04_project_lock_first() -> None:
    sfx = uuid.uuid4().hex[:6]
    max_audit = await _max_audit_id()
    user_id: int | None = None
    approval_ids: list[int] = []
    try:
        async with open_bypass_session() as db:
            dev = await _project(db, "ask-bill-dev")
            qa = await _project(db, "ask-bill-qa")
            bill_domain = await _domain(db, "ask-bill")
            viewer = await _role(db, "PROJECT_VIEWER")
            domain_viewer = await _role(db, "DOMAIN_VIEWER")
            user = await _make_user(
                db,
                f"r2d01_{sfx}",
                project_memberships=(("ask-bill-dev", "PROJECT_OWNER"),),
            )
            user_id = int(user.id)
            _, raw_pat = await _create_project_pat(
                db,
                user_id=user_id,
                project_id=int(dev.id),
                scopes=["case:read"],
            )
            resubmit_row = _approval_row(
                requested_by_id=user_id,
                requested_by_name=user.username,
                kind="JOIN_DOMAIN",
                status="STALE",
                domain_id=int(bill_domain.id),
                detail={
                    "requested_role_id": int(domain_viewer.id),
                    "requested_role_code": domain_viewer.code,
                },
            )
            locked_out_row = _approval_row(
                requested_by_id=user_id,
                requested_by_name=user.username,
                kind="JOIN_PROJECT",
                status="APPROVED",
                project_id=int(qa.id),
                domain_id=int(qa.domain_id),
                detail={
                    "requested_role_id": int(viewer.id),
                    "requested_role_code": viewer.code,
                },
            )
            db.add_all([resubmit_row, locked_out_row])
            await db.commit()
            approval_ids.extend([int(resubmit_row.id), int(locked_out_row.id)])
            resubmit_id, locked_id = int(resubmit_row.id), int(locked_out_row.id)
            dev_id = int(dev.id)
        async with _client() as client:
            admin = await _admin_headers(client)
            _, user_headers = await _login(client, f"r2d01_{sfx}")
            # R2-D01：管理员不再能代他人 resubmit
            resp = await client.post(
                f"/approvals/{resubmit_id}/resubmit",
                headers=admin,
                json={"comment": "admin resubmit"},
            )
            assert resp.status_code == 403, resp.text
            assert "仅申请人" in resp.json()["message"]
            # 申请人本人可正常重提
            resp = await client.post(
                f"/approvals/{resubmit_id}/resubmit",
                headers=user_headers,
                json={"comment": "owner resubmit"},
            )
            assert resp.status_code == 200, resp.text
            assert resp.json()["status"] == "PENDING"

            # R2-D04：锁定 DEV 的 PAT 访问 QA 终态审批 -> 一律 403 APPROVAL_PROJECT_LOCKED
            pat_headers = {
                "Authorization": f"Bearer {raw_pat}",
                "X-Project-Id": str(dev_id),
            }
            checks = [
                await client.get(f"/approvals/{locked_id}", headers=pat_headers),
                await client.post(
                    f"/approvals/{locked_id}/reject",
                    headers=pat_headers,
                    json={"comment": "cross"},
                ),
                # 内容缺失（would-be 422）也必须先返回项目锁 403，零内容 oracle
                await client.post(
                    f"/approvals/{locked_id}/reject",
                    headers=pat_headers,
                    json={},
                ),
                await client.post(
                    f"/approvals/{locked_id}/request-changes",
                    headers=pat_headers,
                    json={"comment": "cross"},
                ),
                await client.post(
                    f"/approvals/{locked_id}/request-changes",
                    headers=pat_headers,
                    json={},
                ),
                await client.post(
                    f"/approvals/{locked_id}/resubmit", headers=pat_headers
                ),
            ]
            for resp in checks:
                assert resp.status_code == 403, resp.text
                assert resp.json()["code"] == "APPROVAL_PROJECT_LOCKED", resp.text
    finally:
        async with open_bypass_session() as db:
            if approval_ids:
                await db.execute(
                    delete(ApprovalRequest).where(ApprovalRequest.id.in_(approval_ids))
                )
            await db.commit()
        if user_id is not None:
            await _cleanup_users([user_id])
        await _purge_audits_after(max_audit)
