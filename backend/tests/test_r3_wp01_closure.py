"""R3-WP01 回归：PAT 下载票据/通知白名单/注册锁定/成员 PATCH/邀请吊销/预锁/候选/发布/分面。"""

from __future__ import annotations

import hashlib
import secrets
import uuid
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from sqlalchemy import delete, func, select
from test_rbac_and_onboarding import _domain, _make_user, _project, _role

from agent_eval.api.v1 import case_workbench
from agent_eval.api.v1.cases import _custom_field_conditions
from agent_eval.api.v1.prompts import PROMPT_SPEC
from agent_eval.core.config import settings
from agent_eval.core.context import (
    CurrentUser,
    ProjectInfo,
    current_project_var,
    project_context,
)
from agent_eval.core.exceptions import ConflictError
from agent_eval.core.permissions import ALL_PERMISSION_CODES
from agent_eval.core.security import hash_api_token
from agent_eval.db.base import now
from agent_eval.db.session import open_bypass_session
from agent_eval.main import app
from agent_eval.mcp.client import InternalBackendClient
from agent_eval.mcp.tools import executions as executions_tool
from agent_eval.models.approval import ApprovalRequest
from agent_eval.models.candidate import CaseCandidate
from agent_eval.models.notification import NotificationDelivery, NotificationEvent
from agent_eval.models.prompt_template import PromptTemplate, PromptTemplateVersion
from agent_eval.models.test_case import TestCase
from agent_eval.models.user import SysAuditLog, SysUser
from agent_eval.models.workspace import (
    DomainMember,
    ProjectInvite,
    ProjectMember,
    SysApiToken,
)
from agent_eval.services.asset_collaboration import publish_asset_to_domain
from agent_eval.services.case_flow import service as case_flow_service
from agent_eval.services.case_workbench import fields as field_service
from agent_eval.services.workspaces.onboarding import upsert_domain_member

pytestmark = [pytest.mark.asyncio, pytest.mark.postgres_rls]
BASE = "http://t/api/v1"


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE)


async def _admin_headers(client: httpx.AsyncClient) -> dict[str, str]:
    resp = await client.post(
        "/auth/login",
        json={"username": settings.admin_username, "password": settings.admin_password},
    )
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def _admin_user() -> CurrentUser:
    return CurrentUser(
        id=1,
        username=settings.admin_username,
        display_name="管理员",
        roles=frozenset({"SYSTEM_ADMIN"}),
        permissions=frozenset(ALL_PERMISSION_CODES),
        is_admin=True,
    )


async def _cleanup_users(user_ids: list[int], event_ids: list[int] | None = None) -> None:
    if not user_ids:
        return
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
        await db.execute(
            delete(NotificationDelivery).where(NotificationDelivery.user_id.in_(user_ids))
        )
        await db.execute(delete(ProjectInvite).where(ProjectInvite.created_by.in_(user_ids)))
        await db.execute(
            delete(ApprovalRequest).where(ApprovalRequest.requested_by_id.in_(user_ids))
        )
        await db.execute(delete(SysApiToken).where(SysApiToken.user_id.in_(user_ids)))
        await db.execute(delete(DomainMember).where(DomainMember.user_id.in_(user_ids)))
        await db.execute(delete(ProjectMember).where(ProjectMember.user_id.in_(user_ids)))
        await db.execute(delete(SysUser).where(SysUser.id.in_(user_ids)))
        await db.commit()


# --------------------------------------------------------------------------- #
# R3-A01：USER PAT allowed_project_ids 贯通通知 REST / 已读 / WS 帮助函数
# --------------------------------------------------------------------------- #
async def test_r3_a01_user_pat_allowed_projects_notification_isolation() -> None:
    sfx = uuid.uuid4().hex[:6]
    user_id: int | None = None
    event_ids: list[int] = []
    delivery_by_key: dict[tuple[str, int], int] = {}
    try:
        async with open_bypass_session() as db:
            dev = await _project(db, "ask-bill-dev")
            qa = await _project(db, "ask-bill-qa")
            user = await _make_user(
                db,
                f"r3a01_{sfx}",
                project_memberships=(
                    ("ask-bill-dev", "PROJECT_OWNER"),
                    ("ask-bill-qa", "PROJECT_OWNER"),
                ),
            )
            user_id = int(user.id)
            raw_pat = "ae_pat_" + secrets.token_urlsafe(24)
            db.add(
                SysApiToken(
                    user_id=user_id,
                    project_id=None,
                    name=f"r3a01-user-{sfx}",
                    token_prefix=raw_pat[:16],
                    token_hash=hash_api_token(raw_pat),
                    scopes=["notification:read"],
                    scope_type="USER",
                    allowed_project_ids=[int(dev.id)],
                    expires_at=now() + timedelta(days=1),
                )
            )
            for tag, proj in (("dev", dev), ("qa", qa)):
                ev = NotificationEvent(
                    event_uid=f"r3a01-{sfx}-{tag}",
                    event_type="task.completed",
                    category="TASK",
                    project_id=int(proj.id),
                    project_code=proj.code,
                    title=f"{tag} secret {sfx}",
                    message=f"{tag} payload",
                    owner_user_id=user_id,
                )
                db.add(ev)
                await db.flush()
                event_ids.append(int(ev.id))
                for kind in ("INBOX", "WEBSOCKET"):
                    row = NotificationDelivery(
                        event_id=int(ev.id),
                        user_id=user_id,
                        delivery_kind=kind,
                        status="SENT",
                    )
                    db.add(row)
                    await db.flush()
                    if kind == "INBOX":
                        delivery_by_key[(tag, int(proj.id))] = int(row.id)
            await db.commit()
            dev_id = int(dev.id)
            qa_id = int(qa.id)
        async with _client() as client:
            headers = {"Authorization": f"Bearer {raw_pat}"}
            inbox = await client.get("/notifications", headers=headers)
            assert inbox.status_code == 200, inbox.text
            body = inbox.json()
            assert body["total"] == 1
            assert body["unread_count"] == 1
            assert [item["project_id"] for item in body["items"]] == [dev_id]

            deliveries = await client.get(
                "/notifications/deliveries",
                headers=headers,
                params={"delivery_kind": "INBOX"},
            )
            assert deliveries.status_code == 200, deliveries.text
            assert deliveries.json()["total"] == 1
            assert deliveries.json()["items"][0]["project_id"] == dev_id

            # 白名单外 B 项目投递不可标记已读
            denied = await client.post(
                f"/notifications/{delivery_by_key[('qa', qa_id)]}/read",
                headers=headers,
            )
            assert denied.status_code == 404, denied.text

            # read-all 只清空白名单内 A 项目未读
            read_all = await client.post("/notifications/read-all", headers=headers)
            assert read_all.status_code == 200, read_all.text
            async with open_bypass_session() as db:
                qa_row = await db.get(NotificationDelivery, delivery_by_key[("qa", qa_id)])
                dev_row = await db.get(NotificationDelivery, delivery_by_key[("dev", dev_id)])
                assert qa_row is not None and qa_row.read_at is None
                assert dev_row is not None and dev_row.read_at is not None

            # WS 补推 / ack / 实时帧白名单
            from agent_eval.api.v1.ws import (
                _notification_ack_result,
                _notification_frame_allowed,
                _notification_initial_replay,
            )

            replay = await _notification_initial_replay(
                user_id,
                None,
                allowed_project_ids=frozenset({dev_id}),
            )
            assert replay["unread"] == 0
            unread, marked = await _notification_ack_result(
                user_id,
                delivery_by_key[("qa", qa_id)],
                allowed_project_ids=frozenset({dev_id}),
            )
            assert marked is None
            assert unread == 0
            assert _notification_frame_allowed(
                {"type": "notification.created", "data": {"project_id": dev_id}},
                frozenset({dev_id}),
            ) is True
            assert _notification_frame_allowed(
                {"type": "notification.created", "data": {"project_id": qa_id}},
                frozenset({dev_id}),
            ) is False
            # 空白名单 fail-closed
            empty = await _notification_initial_replay(
                user_id, None, allowed_project_ids=frozenset()
            )
            assert empty["unread"] == 0
    finally:
        if user_id is not None:
            await _cleanup_users([user_id], event_ids)


# --------------------------------------------------------------------------- #
# R3-A02：PENDING 注册账号禁止直接 LOCKED / 解锁绕过
# --------------------------------------------------------------------------- #
async def test_r3_a02_pending_registration_cannot_lock_or_unlock_bypass() -> None:
    sfx = uuid.uuid4().hex[:6]
    user_id: int | None = None
    approval_id: int | None = None
    max_audit = 0
    try:
        async with open_bypass_session() as db:
            max_audit = int((await db.scalar(select(func.max(SysAuditLog.id)))) or 0)
            pending = SysUser(
                username=f"r3a02_{sfx}",
                username_lower=f"r3a02_{sfx}",
                display_name="Pending",
                email=f"r3a02_{sfx}@example.com",
                password_hash="x",
                status="PENDING",
                must_change_password=False,
                token_version=1,
            )
            db.add(pending)
            await db.flush()
            user_id = int(pending.id)
            approval = ApprovalRequest(
                kind="USER_REGISTRATION",
                category="ACCESS",
                status="PENDING",
                target_scope="PLATFORM",
                resource_type="sys_user",
                resource_id=user_id,
                resource_code=pending.username,
                title="R3A02 注册审批",
                requested_by_id=user_id,
                requested_by_name=pending.username,
                detail_json={},
                dedupe_key=f"R3A02:{uuid.uuid4().hex}",
            )
            db.add(approval)
            await db.flush()
            approval_id = int(approval.id)
            await db.commit()
        async with _client() as client:
            admin = await _admin_headers(client)
            resp = await client.patch(
                f"/users/{user_id}", headers=admin, json={"status": "LOCKED"}
            )
            assert resp.status_code == 409, resp.text
            assert "待审批注册账号不能直接锁定" in resp.text
            unlock = await client.post(f"/users/{user_id}/unlock", headers=admin)
            assert unlock.status_code == 409, unlock.text
        async with open_bypass_session() as db:
            user_row = await db.get(SysUser, user_id)
            appr = await db.get(ApprovalRequest, approval_id)
            assert user_row is not None and user_row.status == "PENDING"
            assert appr is not None and appr.status == "PENDING"
    finally:
        async with open_bypass_session() as db:
            if approval_id:
                await db.execute(delete(ApprovalRequest).where(ApprovalRequest.id == approval_id))
            if user_id:
                await db.execute(delete(SysUser).where(SysUser.id == user_id))
            if max_audit:
                await db.execute(delete(SysAuditLog).where(SysAuditLog.id > max_audit))
            await db.commit()


# --------------------------------------------------------------------------- #
# R3-A03：单条成员 PATCH 同角色 no-op 不收口在途审批
# --------------------------------------------------------------------------- #
async def test_r3_a03_member_patch_noop_keeps_pending_upgrade_approval() -> None:
    sfx = uuid.uuid4().hex[:6]
    user_id: int | None = None
    approval_ids: list[int] = []
    max_audit = 0
    try:
        async with open_bypass_session() as db:
            max_audit = int((await db.scalar(select(func.max(SysAuditLog.id)))) or 0)
            domain = await _domain(db, "ask-bill")
            dev = await _project(db, "ask-bill-dev")
            domain_viewer = await _role(db, "DOMAIN_VIEWER")
            domain_lead = await _role(db, "DOMAIN_QA_LEAD")
            project_viewer = await _role(db, "PROJECT_VIEWER")
            project_owner = await _role(db, "PROJECT_OWNER")
            user = await _make_user(db, f"r3a03_{sfx}")
            user_id = int(user.id)
            dm = DomainMember(
                domain_id=int(domain.id), user_id=user_id, role_id=int(domain_viewer.id)
            )
            pm = ProjectMember(
                project_id=int(dev.id), user_id=user_id, role_id=int(project_viewer.id)
            )
            db.add_all([dm, pm])
            await db.flush()
            domain_member_id = int(dm.id)
            project_member_id = int(pm.id)
            domain_appr = ApprovalRequest(
                kind="UPGRADE_DOMAIN_ROLE",
                category="ACCESS",
                status="PENDING",
                target_scope="DOMAIN",
                source_domain_id=int(domain.id),
                target_domain_id=int(domain.id),
                resource_type="domain_member",
                resource_id=user_id,
                resource_code=f"R3A03-D-{sfx}",
                title="R3A03 域升级",
                requested_by_id=user_id,
                requested_by_name=user.username,
                detail_json={"requested_role_id": int(domain_lead.id)},
                dedupe_key=f"R3A03-D:{uuid.uuid4().hex}",
            )
            project_appr = ApprovalRequest(
                kind="UPGRADE_PROJECT_ROLE",
                category="ACCESS",
                status="PENDING",
                target_scope="PROJECT",
                source_project_id=int(dev.id),
                target_project_id=int(dev.id),
                resource_type="project_member",
                resource_id=user_id,
                resource_code=f"R3A03-P-{sfx}",
                title="R3A03 项目升级",
                requested_by_id=user_id,
                requested_by_name=user.username,
                detail_json={"requested_role_id": int(project_owner.id)},
                dedupe_key=f"R3A03-P:{uuid.uuid4().hex}",
            )
            db.add_all([domain_appr, project_appr])
            await db.flush()
            approval_ids.extend([int(domain_appr.id), int(project_appr.id)])
            await db.commit()
            domain_id = int(domain.id)
            dev_id = int(dev.id)
            viewer_domain_id = int(domain_viewer.id)
            viewer_project_id = int(project_viewer.id)
        async with _client() as client:
            admin = await _admin_headers(client)
            resp = await client.patch(
                f"/workspaces/domains/{domain_id}/members/{domain_member_id}",
                headers=admin,
                json={"role_id": viewer_domain_id},
            )
            assert resp.status_code == 200, resp.text
            resp = await client.patch(
                f"/workspaces/projects/{dev_id}/members/{project_member_id}",
                headers=admin,
                json={"role_id": viewer_project_id},
            )
            assert resp.status_code == 200, resp.text
        async with open_bypass_session() as db:
            for aid in approval_ids:
                row = await db.get(ApprovalRequest, aid)
                assert row is not None and row.status == "PENDING"
    finally:
        async with open_bypass_session() as db:
            if approval_ids:
                await db.execute(
                    delete(ApprovalRequest).where(ApprovalRequest.id.in_(approval_ids))
                )
            if max_audit:
                await db.execute(delete(SysAuditLog).where(SysAuditLog.id > max_audit))
            await db.commit()
        if user_id is not None:
            await _cleanup_users([user_id])


# --------------------------------------------------------------------------- #
# R3-A04：域角色降权同时吊销该域下项目 PROJECT 邀请码
# --------------------------------------------------------------------------- #
async def test_r3_a04_domain_downgrade_revokes_project_invites_in_domain() -> None:
    sfx = uuid.uuid4().hex[:6]
    async with open_bypass_session() as db:
        try:
            domain = await _domain(db, "ask-bill")
            project = await _project(db, "ask-bill-dev")
            owner = await _role(db, "DOMAIN_OWNER")
            viewer = await _role(db, "DOMAIN_VIEWER")
            runner = await _role(db, "PROJECT_RUNNER")
            user = await _make_user(db, f"r3a04_{sfx}")
            db.add(
                DomainMember(
                    domain_id=int(domain.id), user_id=int(user.id), role_id=int(owner.id)
                )
            )
            domain_invite = ProjectInvite(
                target_type="DOMAIN",
                domain_id=int(domain.id),
                role_id=int(viewer.id),
                code_prefix=f"D{sfx[:4].upper()}",
                code_hash=hashlib.sha256(f"d-{sfx}".encode()).hexdigest(),
                max_uses=5,
                used_count=0,
                created_by=int(user.id),
            )
            project_invite = ProjectInvite(
                target_type="PROJECT",
                project_id=int(project.id),
                role_id=int(runner.id),
                code_prefix=f"P{sfx[:4].upper()}",
                code_hash=hashlib.sha256(f"p-{sfx}".encode()).hexdigest(),
                max_uses=5,
                used_count=0,
                created_by=int(user.id),
            )
            db.add_all([domain_invite, project_invite])
            await db.flush()
            await upsert_domain_member(
                db,
                domain_id=int(domain.id),
                user_id=int(user.id),
                role_id=int(viewer.id),
                actor=_admin_user(),
            )
            await db.flush()
            assert domain_invite.revoked_at is not None
            assert project_invite.revoked_at is not None
        finally:
            await db.rollback()


# --------------------------------------------------------------------------- #
# R3-A06：候选转交 resource_id 有效标识 / 在途锁 / 防御式审批
# --------------------------------------------------------------------------- #
async def test_r3_a06_candidate_flow_approval_locator_and_state_guard() -> None:
    suffix = uuid.uuid4().hex[:6]
    async with open_bypass_session() as db:
        try:
            qa = await _project(db, "ask-bill-qa")
            dev = await _project(db, "ask-bill-dev")
            candidate = CaseCandidate(
                project_id=int(qa.id),
                source="TRACE",
                raw_question=f"R3A06 候选 {suffix}",
                draft={
                    "query": "候选问题",
                    "code": f"R3A06-{suffix}",
                    "name": f"R3A06 候选用例 {suffix}",
                    "case_type": "SINGLE",
                    "status": "ACTIVE",
                },
                status="TRIAGED",
            )
            db.add(candidate)
            await db.flush()
            cid = int(candidate.id)
            snapshot = {
                "code": f"R3A06-{suffix}",
                "name": f"R3A06 候选用例 {suffix}",
                "case_type": "SINGLE",
                "status": "ACTIVE",
                "query": "候选问题",
            }
            promotion = case_flow_service._new_flow_approval(
                source=qa,
                target=dev,
                direction="QA_TO_DEV",
                source_case_id=None,
                source_candidate_id=cid,
                lineage=uuid.uuid4().hex,
                attached_trace_uid=None,
                source_revision_version=0,
                source_snapshot=snapshot,
                target_case_id=None,
                action_type="CREATE",
                passed=True,
                gate_report={"passed": True},
                evidence_snapshot=None,
                submit_note=None,
                submitted_by="r3-tester",
                requested_by_id=1,
                title=f"R3A06 转交 {suffix}",
                summary="R3-A06",
            )
            # R3-A06：写入有效定位 ID，且 detail_json.source_candidate_id 可统一查询
            assert promotion.resource_id == cid
            db.add(promotion)
            await db.flush()
            assert (
                await case_flow_service.candidate_inflight_approval_id(db, cid)
                == int(promotion.id)
            )
            # 兼容历史 resource_id=NULL 但 detail_json 有 source_candidate_id 的行
            promotion.resource_id = None
            await db.flush()
            assert (
                await case_flow_service.candidate_inflight_approval_id(db, cid)
                == int(promotion.id)
            )
            promotion.resource_id = cid
            # CHANGES_REQUESTED 同样视为在途
            promotion.status = "CHANGES_REQUESTED"
            await db.flush()
            assert (
                await case_flow_service.candidate_inflight_approval_id(db, cid)
                == int(promotion.id)
            )
            promotion.status = "PENDING"
            await db.flush()

            reviewer = _admin_user()
            outcome = await case_flow_service._approve_qa_to_dev(
                db, promotion, reviewer=reviewer, comment="同意"
            )
            assert outcome.target_case_id
            c_row = await db.get(CaseCandidate, cid)
            assert c_row is not None and c_row.status == "PROMOTED"
            assert c_row.promoted_case_id == int(outcome.target_case_id)

            # 已 PROMOTED 候选再次审批必须拒绝，不得覆盖 promoted_case_id
            promotion.status = "PENDING"
            await db.flush()
            with pytest.raises(ConflictError):
                await case_flow_service._approve_qa_to_dev(
                    db, promotion, reviewer=reviewer, comment="重复"
                )
        finally:
            await db.rollback()


# --------------------------------------------------------------------------- #
# R3-A07：Prompt 审批发布不覆盖名称/描述，无变化幂等跳过
# --------------------------------------------------------------------------- #
async def test_r3_a07_prompt_approval_publish_no_change_and_metadata_preserve() -> None:
    suffix = uuid.uuid4().hex[:6]
    async with open_bypass_session() as db:
        try:
            qa = await _project(db, "ask-bill-qa")
            code = f"R3A07-{suffix}"
            source = PromptTemplate(
                code=code,
                name="Forked Rename Name",
                template_type="LLM_JUDGE",
                description="source desc",
                current_version=1,
                project_id=int(qa.id),
                domain_id=None,
                forked_from_id=None,
            )
            db.add(source)
            await db.flush()
            db.add(
                PromptTemplateVersion(
                    template_id=int(source.id),
                    version=1,
                    content="SAME CONTENT",
                    changelog="v1",
                    created_by="r3",
                    project_id=int(qa.id),
                    domain_id=None,
                )
            )
            target = PromptTemplate(
                code=code,
                name="Domain Original Name",
                template_type="LLM_JUDGE",
                description="domain desc",
                current_version=1,
                project_id=None,
                domain_id=int(qa.domain_id),
            )
            db.add(target)
            await db.flush()
            db.add(
                PromptTemplateVersion(
                    template_id=int(target.id),
                    version=1,
                    content="SAME CONTENT",
                    changelog="domain v1",
                    created_by="r3",
                    project_id=None,
                    domain_id=int(qa.domain_id),
                )
            )
            await db.flush()
            info = ProjectInfo(
                id=int(qa.id), code=qa.code, stage=qa.stage, domain_id=int(qa.domain_id)
            )
            token = current_project_var.set(info)
            try:
                no_change = await publish_asset_to_domain(
                    db,
                    PROMPT_SPEC,
                    int(source.id),
                    _admin_user(),
                    overwrite=True,
                    complete_pending=False,
                    commit=False,
                )
                assert int(no_change.id) == int(target.id)
                assert no_change.name == "Domain Original Name"
                assert no_change.description == "domain desc"
                assert int(no_change.current_version) == 1
                versions = (
                    await db.execute(
                        select(PromptTemplateVersion.version)
                        .where(PromptTemplateVersion.template_id == int(target.id))
                        .order_by(PromptTemplateVersion.version)
                    )
                ).scalars().all()
                assert list(versions) == [1]
                assert getattr(no_change, "_domain_publish_event_info", None) is None
                audit_count = int(
                    await db.scalar(
                        select(func.count(SysAuditLog.id)).where(
                            SysAuditLog.resource_id == str(target.id),
                            SysAuditLog.action.like("asset:publish_domain_%"),
                        )
                    )
                    or 0
                )
                assert audit_count == 0

                # 内容变化：版本递增但名称/描述保持域目标原值
                db.add(
                    PromptTemplateVersion(
                        template_id=int(source.id),
                        version=2,
                        content="NEW CONTENT",
                        changelog="v2",
                        created_by="r3",
                        project_id=int(qa.id),
                        domain_id=None,
                    )
                )
                source.current_version = 2
                await db.flush()
                changed = await publish_asset_to_domain(
                    db,
                    PROMPT_SPEC,
                    int(source.id),
                    _admin_user(),
                    overwrite=True,
                    complete_pending=False,
                    commit=False,
                )
                assert int(changed.id) == int(target.id)
                assert changed.name == "Domain Original Name"
                assert changed.description == "domain desc"
                assert int(changed.current_version) == 2
                versions = (
                    await db.execute(
                        select(PromptTemplateVersion.version, PromptTemplateVersion.content)
                        .where(PromptTemplateVersion.template_id == int(target.id))
                        .order_by(PromptTemplateVersion.version)
                    )
                ).all()
                assert [(int(v), c) for v, c in versions] == [
                    (1, "SAME CONTENT"),
                    (2, "NEW CONTENT"),
                ]
            finally:
                current_project_var.reset(token)
        finally:
            await db.rollback()


# --------------------------------------------------------------------------- #
# R3-A08：MULTI_SELECT 非数组脏值分面与筛选口径一致
# --------------------------------------------------------------------------- #
async def test_r3_a08_multi_select_dirty_scalar_unset_facet_equals_filter() -> None:
    suffix = uuid.uuid4().hex[:6]
    field_id: int | None = None
    case_ids: list[int] = []
    async with open_bypass_session() as db:
        try:
            project = await _project(db, "ask-bill-dev")
            key = f"r3multi_{suffix}"
            field = await field_service.create_field_definition(
                db,
                data={
                    "key": key,
                    "label": f"R3 多选 {suffix}",
                    "field_type": "MULTI_SELECT",
                    "options": [
                        {"value": "A", "label": "A"},
                        {"value": "B", "label": "B"},
                    ],
                },
                project_id=int(project.id),
                operator="r3-tester",
            )
            field_id = int(field.id)
            info = ProjectInfo(
                id=int(project.id),
                code=project.code,
                stage=project.stage,
                domain_id=int(project.domain_id),
            )
            with project_context(int(project.id), "DEV", bypass_rls=True):
                baseline = await case_workbench.get_case_facets(
                    facet_field=f"custom:{key}",
                    db=db,
                    project=info,
                )
            baseline_unset = next(
                (item.count for item in baseline.items if item.value == "未设置"), 0
            )
            cases = [
                TestCase(
                    project_id=int(project.id),
                    code=f"R3A08-{suffix}-1",
                    name="missing",
                    case_type="SINGLE",
                    query="q",
                    custom_fields={},
                    lineage_key=uuid.uuid4().hex,
                ),
                TestCase(
                    project_id=int(project.id),
                    code=f"R3A08-{suffix}-2",
                    name="dirty scalar",
                    case_type="SINGLE",
                    query="q",
                    custom_fields={key: "A"},
                    lineage_key=uuid.uuid4().hex,
                ),
                TestCase(
                    project_id=int(project.id),
                    code=f"R3A08-{suffix}-3",
                    name="empty",
                    case_type="SINGLE",
                    query="q",
                    custom_fields={key: []},
                    lineage_key=uuid.uuid4().hex,
                ),
            ]
            db.add_all(cases)
            await db.flush()
            case_ids = [int(item.id) for item in cases]
            await db.commit()
            with project_context(int(project.id), "DEV", bypass_rls=True):
                facets = await case_workbench.get_case_facets(
                    facet_field=f"custom:{key}",
                    db=db,
                    project=info,
                )
            unset_count = next(
                item.count for item in facets.items if item.value == "未设置"
            )
            # 新增 3 条脏值用例全部归入未设置桶（原项目存量用例均缺该字段）
            assert unset_count - baseline_unset == 3
            conditions = _custom_field_conditions(
                {key: "__EMPTY__"}, [field], dialect="postgresql"
            )
            filtered = int(
                await db.scalar(
                    select(func.count(TestCase.id)).where(
                        TestCase.project_id == int(project.id),
                        TestCase.code.like(f"R3A08-{suffix}-%"),
                        *conditions,
                    )
                )
                or 0
            )
            assert filtered == 3
        finally:
            await db.rollback()
    async with open_bypass_session() as db:
        if case_ids:
            await db.execute(delete(TestCase).where(TestCase.id.in_(case_ids)))
        if field_id:
            from agent_eval.models.case_workbench import CaseFieldDefinition

            await db.execute(
                delete(CaseFieldDefinition).where(CaseFieldDefinition.id == field_id)
            )
        await db.commit()


# --------------------------------------------------------------------------- #
# R3-A14 / R3-D02：MCP PAT 导出端到端（xlsx + jsonl+gzip 真实 HTTP 200）
# --------------------------------------------------------------------------- #
async def test_r3_a14_d02_mcp_pat_export_end_to_end() -> None:
    sfx = uuid.uuid4().hex[:6]
    user_id: int | None = None
    max_audit = 0
    try:
        async with open_bypass_session() as db:
            from agent_eval.models.execution import ExecutionRecord
            from agent_eval.models.task import BatchTask

            max_audit = int((await db.scalar(select(func.max(SysAuditLog.id)))) or 0)
            dev = await _project(db, "ask-bill-dev")
            task_id = await db.scalar(
                select(ExecutionRecord.task_id)
                .join(BatchTask, BatchTask.id == ExecutionRecord.task_id)
                .where(BatchTask.project_id == int(dev.id))
                .limit(1)
            )
            if task_id is None:
                pytest.skip("seed task/execution unavailable")
            user = await _make_user(
                db,
                f"r3a14_{sfx}",
                project_memberships=(("ask-bill-dev", "PROJECT_OWNER"),),
            )
            user_id = int(user.id)
            raw_pat = "ae_pat_" + secrets.token_urlsafe(24)
            token = SysApiToken(
                user_id=user_id,
                project_id=int(dev.id),
                name=f"r3a14-{sfx}",
                token_prefix=raw_pat[:16],
                token_hash=hash_api_token(raw_pat),
                scopes=["task:read", "task:export"],
                scope_type="PROJECT",
                expires_at=now() + timedelta(days=1),
            )
            db.add(token)
            await db.flush()
            token_id = int(token.id)
            await db.commit()
            dev_id = int(dev.id)
            task_id = int(task_id)

        from agent_eval.core.context import (
            mcp_actor_id_var,
            mcp_allowed_projects_var,
            mcp_connection_project_var,
            mcp_project_id_var,
            mcp_scopes_var,
            mcp_token_id_var,
            mcp_token_scope_type_var,
            mcp_token_var,
        )

        tokens = [
            mcp_token_var.set(raw_pat),
            mcp_project_id_var.set(dev_id),
            mcp_connection_project_var.set(dev_id),
            mcp_scopes_var.set(frozenset({"task:read", "task:export"})),
            mcp_actor_id_var.set(user_id),
            mcp_token_scope_type_var.set("PROJECT"),
            mcp_token_id_var.set(token_id),
            mcp_allowed_projects_var.set(None),
        ]
        client = InternalBackendClient(app)
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://t"
            ) as http:
                for fmt, compress in (("xlsx", "none"), ("jsonl", "gzip")):
                    result = await executions_tool.task_export_info(
                        client,
                        task_id=task_id,
                        format=fmt,
                        compress=compress,
                    )
                    assert result.ok is True, result
                    url = urlparse(result.web_url or "")
                    parsed_q = parse_qs(url.query)
                    assert parsed_q.get("ticket"), result.web_url
                    resp = await http.get(f"{url.path}?{url.query}")
                    assert resp.status_code == 200, (fmt, compress, resp.text[:200])
                result_jsonl = await executions_tool.export_results(
                    client,
                    target="task_results",
                    target_id=task_id,
                    format="jsonl",
                    compress="gzip",
                )
                assert result_jsonl.ok is True, result_jsonl
                url = urlparse(result_jsonl.web_url or "")
                resp = await http.get(f"{url.path}?{url.query}")
                assert resp.status_code == 200, resp.text[:200]
                result_xlsx = await executions_tool.export_results(
                    client,
                    target="task_results",
                    target_id=task_id,
                    format="xlsx",
                )
                assert result_xlsx.ok is True, result_xlsx
                url = urlparse(result_xlsx.web_url or "")
                resp = await http.get(f"{url.path}?{url.query}")
                assert resp.status_code == 200, resp.text[:200]
        finally:
            await client.aclose()
            for var, tok in reversed(
                list(
                    zip(
                        (
                            mcp_token_var,
                            mcp_project_id_var,
                            mcp_connection_project_var,
                            mcp_scopes_var,
                            mcp_actor_id_var,
                            mcp_token_scope_type_var,
                            mcp_token_id_var,
                            mcp_allowed_projects_var,
                        ),
                        tokens,
                        strict=True,
                    )
                )
            ):
                var.reset(tok)
    finally:
        if user_id is not None:
            await _cleanup_users([user_id])
        async with open_bypass_session() as db:
            if max_audit:
                await db.execute(delete(SysAuditLog).where(SysAuditLog.id > max_audit))
                await db.commit()
