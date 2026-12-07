"""ARCH-009 统一审批中心、单表归一与共享态治理回归。"""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest
from sqlalchemy import delete, func, select, text

from agent_eval.core.context import CurrentUser, ProjectInfo
from agent_eval.core.crypto import decrypt_value, encrypt_value
from agent_eval.core.exceptions import ConflictError, ForbiddenError
from agent_eval.core.permissions import ALL_PERMISSION_CODES
from agent_eval.db.session import SessionLocal, open_bypass_session
from agent_eval.main import app
from agent_eval.models.approval import ApprovalRequest
from agent_eval.models.candidate import Caliber
from agent_eval.models.enums import ApprovalKind, ApprovalStatus
from agent_eval.models.environment import Environment, EnvironmentVariable
from agent_eval.models.model_config import ModelConfig
from agent_eval.models.user import SysUser
from agent_eval.models.workspace import AgentDomain, Project, ProjectMember
from agent_eval.services.approvals import ApprovalService
from agent_eval.services.approvals.handlers import handler_for
from agent_eval.services.notifications.catalog import (
    CATEGORY_APPROVAL,
    NotificationEventDef,
    all_event_defs,
)
from agent_eval.services.notifications.matcher import user_has_permission

pytestmark = pytest.mark.asyncio

DEV_CODE = "ask-bill-dev"
QA_CODE = "ask-bill-qa"


async def _user_id(username: str) -> int:
    async with open_bypass_session() as db:
        uid = await db.scalar(select(SysUser.id).where(SysUser.username == username))
    assert uid is not None
    return int(uid)


async def _admin() -> CurrentUser:
    uid = await _user_id("admin")
    return CurrentUser(
        id=uid,
        username="admin",
        display_name="管理员",
        roles=frozenset({"SYSTEM_ADMIN"}),
        permissions=frozenset(ALL_PERMISSION_CODES),
        is_admin=True,
    )


async def _qa_lead() -> CurrentUser:
    uid = await _user_id("bill_qa_lead")
    return CurrentUser(
        id=uid,
        username="bill_qa_lead",
        display_name="问账 QA 负责人",
        roles=frozenset({"DOMAIN_QA_LEAD"}),
        permissions=frozenset(),
        is_admin=False,
    )


async def _project(code: str) -> Project:
    async with open_bypass_session() as db:
        row = await db.scalar(select(Project).where(Project.code == code))
    assert row is not None
    return row


async def _project_info(code: str) -> ProjectInfo:
    row = await _project(code)
    return ProjectInfo(
        id=int(row.id), code=row.code, stage=row.stage, domain_id=int(row.domain_id)
    )


async def _temp_user() -> int:
    suffix = uuid.uuid4().hex[:10]
    async with open_bypass_session() as db:
        row = SysUser(
            username=f"arch009_{suffix}",
            username_lower=f"arch009_{suffix}",
            display_name="ARCH009 测试账号",
            password_hash="x",
            status="ACTIVE",
            must_change_password=False,
            token_version=1,
        )
        db.add(row)
        await db.commit()
        return int(row.id)


async def _drop_user(user_id: int) -> None:
    async with open_bypass_session() as db:
        await db.execute(delete(ApprovalRequest).where(ApprovalRequest.requested_by_id == user_id))
        await db.execute(delete(SysUser).where(SysUser.id == user_id))
        await db.commit()


def test_all_11_kinds_and_4_handlers_are_registered() -> None:
    kinds = {item.value for item in ApprovalKind}
    assert len(kinds) == 11
    for kind in kinds:
        handler = handler_for(kind)
        assert kind in handler.kinds
    statuses = {item.value for item in ApprovalStatus}
    assert statuses == {
        "PENDING",
        "APPROVED",
        "REJECTED",
        "CHANGES_REQUESTED",
        "WITHDRAWN",
        "EXPIRED",
        "STALE",
        "FAILED_PRECONDITION",
    }


def test_notification_catalog_has_13_approval_events() -> None:
    events = [item for item in all_event_defs() if item.category == CATEGORY_APPROVAL]
    assert len(events) == 13
    for item in events:
        assert item.suggested_tools == ("manage_approvals",)


async def test_join_project_dedupe_self_review_and_break_glass() -> None:
    admin = await _admin()
    suffix = uuid.uuid4().hex[:8]
    async with open_bypass_session() as db:
        domain = AgentDomain(code=f"arch009-{suffix}", name="ARCH009 临时域", is_active=True)
        db.add(domain)
        await db.flush()
        project = Project(
            domain_id=int(domain.id),
            code=f"arch009-{suffix}",
            name="ARCH009 临时项目",
            stage="DEV",
            is_active=True,
        )
        db.add(project)
        await db.commit()
        project_id, domain_id = int(project.id), int(domain.id)
    info = ProjectInfo(id=project_id, code=f"arch009-{suffix}", stage="DEV", domain_id=domain_id)
    svc = ApprovalService()
    try:
        rows = await svc.submit(
            kind="JOIN_PROJECT",
            payload={"project_id": project_id, "requested_role_id": 7, "reason": "pytest"},
            user=admin,
            project=info,
        )
        approval_id = int(rows[0].id)
        assert rows[0].status == "PENDING"
        with pytest.raises(ConflictError):
            await svc.submit(
                kind="JOIN_PROJECT",
                payload={"project_id": project_id, "requested_role_id": 7},
                user=admin,
                project=info,
            )
        with pytest.raises(ForbiddenError):
            await svc.approve(approval_id, user=admin)
        result = await svc.approve(
            approval_id,
            user=admin,
            action=__import__(
                "agent_eval.services.approvals.handlers.base", fromlist=["ReviewAction"]
            ).ReviewAction(break_glass=True),
        )
        assert result["status"] == "APPROVED"
        async with open_bypass_session() as db:
            member = await db.scalar(
                select(ProjectMember.id).where(
                    ProjectMember.project_id == project_id,
                    ProjectMember.user_id == admin.id,
                )
            )
            assert member is not None
    finally:
        async with open_bypass_session() as db:
            await db.execute(delete(ProjectMember).where(ProjectMember.project_id == project_id))
            await db.execute(delete(ApprovalRequest).where(ApprovalRequest.target_project_id == project_id))
            await db.execute(delete(Project).where(Project.id == project_id))
            await db.execute(delete(AgentDomain).where(AgentDomain.id == domain_id))
            await db.commit()


async def test_asset_publish_stale_and_secret_preserved() -> None:
    admin = await _admin()
    qa_lead = await _qa_lead()
    dev_info = await _project_info(DEV_CODE)
    suffix = uuid.uuid4().hex[:8]
    key = f"ARCH009-SECRET-{suffix}"
    async with open_bypass_session() as db:
        source = Caliber(
            key=key,
            name="ARCH009 口径",
            definition="v1",
            project_id=dev_info.id,
            domain_id=None,
        )
        db.add(source)
        await db.commit()
        source_id = int(source.id)
    svc = ApprovalService()
    try:
        rows = await svc.submit(
            kind="ASSET_PUBLISH",
            payload={"resource_type": "caliber", "resource_id": source_id},
            user=admin,
            project=dev_info,
        )
        approval_id = int(rows[0].id)
        detail = await svc.get_detail(approval_id, user=admin)
        assert detail["detail_json"]["source_preview"]["key"] == key
        async with open_bypass_session() as db:
            row = await db.get(Caliber, source_id)
            row.definition = "v2-drifted"
            await db.commit()
        with pytest.raises(ConflictError):
            await svc.approve(approval_id, user=qa_lead)
        async with open_bypass_session() as db:
            status = await db.scalar(
                select(ApprovalRequest.status).where(ApprovalRequest.id == approval_id)
            )
            assert status == "STALE"
    finally:
        async with open_bypass_session() as db:
            await db.execute(delete(ApprovalRequest).where(ApprovalRequest.resource_id == source_id))
            await db.execute(
                delete(Caliber).where(
                    Caliber.key == key,
                    Caliber.project_id.is_(None),
                )
            )
            await db.execute(delete(Caliber).where(Caliber.id == source_id))
            await db.commit()

    # ---- 覆盖发布保留目标既有密文，审批表不含明文密钥 ----
    code = f"arch009-model-{suffix}"
    old_secret = f"OLD-{suffix}"
    new_secret = f"NEW-{suffix}"
    async with open_bypass_session() as db:
        source_model = ModelConfig(
            code=code,
            name="源模型",
            role="JUDGE",
            model_name="gpt-4o-mini",
            base_url="https://api.example.com/v1",
            api_key_encrypted=encrypt_value(new_secret),
            project_id=dev_info.id,
            domain_id=None,
        )
        target_model = ModelConfig(
            code=code,
            name="目标共享模型",
            role="JUDGE",
            model_name="gpt-4o-mini",
            base_url="https://api.example.com/v1",
            api_key_encrypted=encrypt_value(old_secret),
            project_id=None,
            domain_id=dev_info.domain_id,
        )
        db.add_all([source_model, target_model])
        await db.commit()
        source_model_id, target_model_id = int(source_model.id), int(target_model.id)
    try:
        rows = await svc.submit(
            kind="ASSET_PUBLISH",
            payload={
                "resource_type": "model_config",
                "resource_id": source_model_id,
                "overwrite_existing": True,
            },
            user=admin,
            project=dev_info,
        )
        approval_id = int(rows[0].id)
        detail = await svc.get_detail(approval_id, user=admin)
        serialized = str(detail)
        assert old_secret not in serialized and new_secret not in serialized
        assert detail["detail_json"]["source_preview"].get("api_key_encrypted") in (None, "***")
        await svc.approve(approval_id, user=qa_lead)
        async with open_bypass_session() as db:
            target = await db.get(ModelConfig, target_model_id)
            assert decrypt_value(target.api_key_encrypted) == old_secret
            assert int(target.version) >= 2
    finally:
        async with open_bypass_session() as db:
            await db.execute(
                delete(ApprovalRequest).where(
                    ApprovalRequest.resource_id.in_([source_model_id, target_model_id])
                )
            )
            await db.execute(delete(ModelConfig).where(ModelConfig.id.in_([source_model_id, target_model_id])))
            await db.commit()


async def test_env_share_personal_to_project_shared() -> None:
    admin = await _admin()
    dev_info = await _project_info(DEV_CODE)
    applicant_id = await _temp_user()
    suffix = uuid.uuid4().hex[:8]
    async with open_bypass_session() as db:
        env = Environment(
            code=f"ARCH009-ENV-{suffix}",
            name="ARCH009 个人环境",
            base_url="https://example.com",
            project_id=dev_info.id,
            visibility="PERSONAL",
            owner_user_id=applicant_id,
        )
        db.add(env)
        await db.flush()
        db.add(EnvironmentVariable(environment_id=env.id, key="TOKEN", is_secret=True, project_id=dev_info.id))
        await db.commit()
        env_id = int(env.id)
    applicant = CurrentUser(
        id=applicant_id,
        username=f"arch009_{suffix}",
        display_name="申请人",
        roles=frozenset(),
        permissions=frozenset(),
        is_admin=False,
    )
    svc = ApprovalService()
    try:
        rows = await svc.submit(
            kind="ENV_SHARE_IN_PROJECT",
            payload={"env_id": env_id},
            user=applicant,
            project=dev_info,
        )
        detail = await svc.get_detail(int(rows[0].id), user=admin)
        assert detail["detail_json"]["secret_variable_keys"] == ["TOKEN"]
        assert detail["detail_json"]["variable_keys"] == ["TOKEN"]
        await svc.approve(int(rows[0].id), user=admin)
        async with open_bypass_session() as db:
            env = await db.get(Environment, env_id)
            assert env.visibility == "SHARED" and env.owner_user_id is None
    finally:
        async with open_bypass_session() as db:
            await db.execute(delete(EnvironmentVariable).where(EnvironmentVariable.environment_id == env_id))
            await db.execute(delete(ApprovalRequest).where(ApprovalRequest.resource_id == env_id))
            await db.execute(delete(Environment).where(Environment.id == env_id))
            await db.commit()
        await _drop_user(applicant_id)


async def test_datasource_publish_and_legacy_request_publish_removed() -> None:
    paths = [
        ("POST", "/data-sources/1/publish-to-domain"),
        ("POST", "/data-sources/1/sync-upstream"),
        ("POST", "/data-sources/1/request-publish"),
        ("POST", "/models/1/request-publish"),
        ("POST", "/prompts/1/request-publish"),
        ("POST", "/environments/1/request-publish"),
        ("POST", "/case-flow/promotions"),
    ]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://t/api/v1"
    ) as client:
        for method, path in paths:
            response = await client.request(method, path)
            assert response.status_code in (404, 405), (path, response.status_code)


async def test_domain_asset_notification_includes_qa_maintainer_and_user_scope() -> None:
    qa_lead_id = await _user_id("bill_qa_lead")
    domain_id = int((await _project(QA_CODE)).domain_id)
    defn = NotificationEventDef(
        event_type="approval.asset_publish_requested",
        category=CATEGORY_APPROVAL,
        display_name="共享资产发布",
        description="x",
        required_permission="domain:asset_write",
        scope="DOMAIN",
    )
    async with open_bypass_session() as db:
        assert await user_has_permission(
            db, qa_lead_id, defn, project_id=None, domain_id=domain_id
        )
    user_defn = NotificationEventDef(
        event_type="approval.approved",
        category=CATEGORY_APPROVAL,
        display_name="审批通过",
        description="x",
        required_permission="",
        scope="USER",
    )
    async with open_bypass_session() as db:
        assert await user_has_permission(
            db, qa_lead_id, user_defn, project_id=None, domain_id=None
        )


@pytest.mark.postgres_rls
async def test_approval_request_rls_enabled_and_zero_leak_without_context() -> None:
    async with open_bypass_session() as db:
        row = ApprovalRequest(
            kind="USER_REGISTRATION",
            category="ACCESS",
            status="PENDING",
            target_scope="PLATFORM",
            resource_type="sys_user",
            requested_by_id=1,
            requested_by_name="rls_probe",
            title="RLS probe",
            dedupe_key=f"RLS:{uuid.uuid4().hex}",
        )
        db.add(row)
        await db.commit()
        approval_id = int(row.id)
        policy = await db.scalar(
            text(
                "SELECT policyname FROM pg_policies "
                "WHERE tablename='approval_request' AND policyname='p_approval_participant'"
            )
        )
        assert policy == "p_approval_participant"
    try:
        async with SessionLocal() as db:
            visible = int(
                (
                    await db.execute(
                        select(func.count()).select_from(ApprovalRequest)
                    )
                ).scalar_one()
            )
        assert visible == 0
    finally:
        async with open_bypass_session() as db:
            await db.execute(delete(ApprovalRequest).where(ApprovalRequest.id == approval_id))
            await db.commit()


async def test_mcp_manage_approvals_approve_requires_confirm_token() -> None:
    from agent_eval.mcp.tools.approvals import manage_approvals_impl

    calls: list[tuple[str, str]] = []

    class FakeClient:
        async def request_json(self, method: str, path: str, **_kwargs: Any) -> Any:
            calls.append((method, path))
            if method == "GET":
                return {"id": 38, "status": "PENDING", "kind": "CASE_PROMOTION"}
            return {"id": 38, "status": "APPROVED"}

    client = FakeClient()
    preview = await manage_approvals_impl(client, action="approve", approval_id=38, comment="ok")
    assert preview.data and preview.data["confirm_required"] is True
    assert not any(method == "POST" for method, _ in calls)
    token = preview.data["confirm_token"]
    executed = await manage_approvals_impl(
        client,
        action="approve",
        approval_id=38,
        comment="ok",
        confirm_token=token,
    )
    assert executed.data["status"] == "APPROVED"
    assert ("POST", "/approvals/38/approve") in calls


async def test_pat_cannot_approve_access_request() -> None:
    admin = await _admin()
    suffix = uuid.uuid4().hex[:8]
    qa_requester = await _user_id("bill_qa_lead")
    async with open_bypass_session() as db:
        row = ApprovalRequest(
            kind="JOIN_DOMAIN",
            category="ACCESS",
            status="PENDING",
            target_scope="DOMAIN",
            target_domain_id=1,
            resource_type="domain_member",
            requested_by_id=qa_requester,
            requested_by_name="someone",
            title="入域申请",
            dedupe_key=f"PAT:{suffix}",
        )
        db.add(row)
        await db.commit()
        approval_id = int(row.id)
    pat = CurrentUser(
        id=admin.id,
        username="pat_user",
        display_name="PAT",
        roles=frozenset(),
        permissions=frozenset(),
        is_admin=False,
        is_pat=True,
    )
    try:
        svc = ApprovalService()
        with pytest.raises(ForbiddenError):
            await svc.approve(approval_id, user=pat)
    finally:
        async with open_bypass_session() as db:
            await db.execute(delete(ApprovalRequest).where(ApprovalRequest.id == approval_id))
            await db.commit()
