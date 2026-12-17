"""ARCH-009 统一审批中心、单表归一与共享态治理回归。"""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import DBAPIError

from agent_eval.core.context import (
    CurrentUser,
    ProjectInfo,
    can_write_domain_var,
    current_domain_id_var,
    current_project_id_var,
    current_user_id_var,
)
from agent_eval.core.crypto import decrypt_value, encrypt_value
from agent_eval.core.exceptions import ConflictError, ForbiddenError, ValidationError
from agent_eval.core.permissions import ALL_PERMISSION_CODES
from agent_eval.db.session import SessionLocal, open_bypass_session
from agent_eval.main import app
from agent_eval.models.approval import ApprovalRequest
from agent_eval.models.candidate import Caliber
from agent_eval.models.enums import ApprovalKind, ApprovalStatus
from agent_eval.models.environment import Environment, EnvironmentVariable
from agent_eval.models.model_config import ModelConfig
from agent_eval.models.user import SysRole, SysUser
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
    # D3-03：注册 approval.stale 后目录共 14 个审批事件（原 13 + stale）
    events = [item for item in all_event_defs() if item.category == CATEGORY_APPROVAL]
    assert len(events) == 14
    for item in events:
        assert item.suggested_tools == ("manage_approvals",)


async def test_join_project_dedupe_self_review_and_break_glass() -> None:
    """入组审批：重复提交 409、禁止自审、break_glass 仅限平台管理员、终态不可重复决策。

    D3-02 之后申请人改为普通活跃账号（真实成员行断言），管理员作为审批人；自审禁令由
    「申请人自己审批 → 403」覆盖，并额外断言超管自申自审不产生幽灵成员行。
    """
    admin = await _admin()
    suffix = uuid.uuid4().hex[:8]
    requester_id = await _temp_user()
    requester = CurrentUser(
        id=requester_id,
        username=f"arch009_{suffix}",
        display_name="申请人",
        roles=frozenset({"PLATFORM_MEMBER"}),
        permissions=frozenset(),
        is_admin=False,
    )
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
        # AUDIT-037：按角色 code 动态解析活跃 PROJECT 角色 id，不硬编码主键
        runner_role_id = await db.scalar(
            select(SysRole.id).where(
                SysRole.code == "PROJECT_RUNNER",
                SysRole.scope == "PROJECT",
                SysRole.status == "ACTIVE",
            )
        )
        assert runner_role_id is not None
    info = ProjectInfo(id=project_id, code=f"arch009-{suffix}", stage="DEV", domain_id=domain_id)
    svc = ApprovalService()
    try:
        rows = await svc.submit(
            kind="JOIN_PROJECT",
            payload={"project_id": project_id, "requested_role_id": int(runner_role_id), "reason": "pytest"},
            user=requester,
            project=info,
        )
        approval_id = int(rows[0].id)
        assert rows[0].status == "PENDING"
        with pytest.raises(ConflictError):
            await svc.submit(
                kind="JOIN_PROJECT",
                payload={"project_id": project_id, "requested_role_id": int(runner_role_id)},
                user=requester,
                project=info,
            )
        # 申请人不具备审批权限：禁止自审
        with pytest.raises(ForbiddenError):
            await svc.approve(approval_id, user=requester)
        # break_glass 仅限平台管理员；非管理员审批人即使携带也被拒绝
        with pytest.raises(ForbiddenError):
            await svc.approve(
                approval_id,
                user=requester,
                action=__import__(
                    "agent_eval.services.approvals.handlers.base", fromlist=["ReviewAction"]
                ).ReviewAction(break_glass=True),
            )
        result = await svc.approve(
            approval_id,
            user=admin,
            action=__import__(
                "agent_eval.services.approvals.handlers.base", fromlist=["ReviewAction"]
            ).ReviewAction(break_glass=True),
        )
        assert result["status"] == "APPROVED"
        # P2-17：已终态审批单不可重复决策（409），而非静默成功。
        with pytest.raises(ConflictError):
            await svc.approve(approval_id, user=admin)
        async with open_bypass_session() as db:
            member = await db.scalar(
                select(ProjectMember.id).where(
                    ProjectMember.project_id == project_id,
                    ProjectMember.user_id == requester_id,
                )
            )
            assert member is not None
        # D3-02：超管自申自审 + break_glass 仍可通过（AUDIT-003），但不得产生幽灵成员行
        admin_rows = await svc.submit(
            kind="JOIN_PROJECT",
            payload={"project_id": project_id, "requested_role_id": int(runner_role_id), "reason": "超管自审"},
            user=admin,
            project=info,
        )
        admin_approval_id = int(admin_rows[0].id)
        admin_result = await svc.approve(
            admin_approval_id,
            user=admin,
            action=__import__(
                "agent_eval.services.approvals.handlers.base", fromlist=["ReviewAction"]
            ).ReviewAction(break_glass=True),
        )
        assert admin_result["status"] == "APPROVED"
        async with open_bypass_session() as db:
            admin_member = await db.scalar(
                select(ProjectMember.id).where(
                    ProjectMember.project_id == project_id,
                    ProjectMember.user_id == admin.id,
                )
            )
            assert admin_member is None, "系统管理员通过入组审批不得写入不可见且不可移除的成员行"
    finally:
        async with open_bypass_session() as db:
            await db.execute(delete(ProjectMember).where(ProjectMember.project_id == project_id))
            await db.execute(delete(ApprovalRequest).where(ApprovalRequest.target_project_id == project_id))
            await db.execute(delete(Project).where(Project.id == project_id))
            await db.execute(delete(AgentDomain).where(AgentDomain.id == domain_id))
            await db.commit()
        await _drop_user(requester_id)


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


async def test_withdraw_notification_inherits_submitted_scope_and_has_recipients() -> None:
    """P2-05：approval.withdrawn 按 kind 继承提交通知的 PROJECT 作用域，必须有接收人。"""
    from agent_eval.models.notification import NotificationDelivery, NotificationEvent

    admin = await _admin()
    dev_info = await _project_info(DEV_CODE)
    suffix = uuid.uuid4().hex[:8]
    async with open_bypass_session() as db:
        row = ApprovalRequest(
            kind="JOIN_PROJECT",
            category="ACCESS",
            status="PENDING",
            target_scope="PROJECT",
            source_project_id=dev_info.id,
            target_project_id=dev_info.id,
            resource_type="project_member",
            requested_by_id=admin.id,
            requested_by_name=admin.username,
            title="撤回通知接收人回归",
            dedupe_key=f"WITHDRAW-NOTIFY:{suffix}",
        )
        db.add(row)
        await db.commit()
        approval_id = int(row.id)
    event_id: int | None = None
    try:
        await ApprovalService().withdraw(approval_id, user=admin)
        async with open_bypass_session() as db:
            event = (
                await db.execute(
                    select(NotificationEvent).where(
                        NotificationEvent.event_type == "approval.withdrawn",
                        NotificationEvent.resource_id == str(approval_id),
                    )
                )
            ).scalars().first()
            assert event is not None and event.project_id == dev_info.id
            event_id = int(event.id)
            deliveries = (
                await db.execute(
                    select(NotificationDelivery).where(
                        NotificationDelivery.event_id == event_id
                    )
                )
            ).scalars().all()
            assert deliveries, "撤回通知必须有接收人"
    finally:
        async with open_bypass_session() as db:
            if event_id is not None:
                await db.execute(
                    delete(NotificationDelivery).where(
                        NotificationDelivery.event_id == event_id
                    )
                )
                await db.execute(
                    delete(NotificationEvent).where(NotificationEvent.id == event_id)
                )
            await db.execute(
                delete(ApprovalRequest).where(ApprovalRequest.id == approval_id)
            )
            await db.commit()


async def test_asset_resubmit_refreshes_stale_snapshot_and_can_approve() -> None:
    admin = await _admin()
    qa_lead = await _qa_lead()
    dev_info = await _project_info(DEV_CODE)
    suffix = uuid.uuid4().hex[:8]
    key = f"ARCH009-RESUBMIT-{suffix}"
    async with open_bypass_session() as db:
        source = Caliber(
            key=key,
            name="ARCH009 重提口径",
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
        old_hash = rows[0].source_hash
        async with open_bypass_session() as db:
            row = await db.get(Caliber, source_id)
            row.definition = "v2-after-stale"
            await db.commit()
        with pytest.raises(ConflictError):
            await svc.approve(approval_id, user=qa_lead)
        detail = await svc.resubmit(approval_id, user=admin)
        assert detail["status"] == "PENDING"
        assert detail["source_version"] == 1
        async with open_bypass_session() as db:
            refreshed = await db.get(ApprovalRequest, approval_id)
            assert refreshed is not None and refreshed.source_hash != old_hash
            assert refreshed.detail_json["source_preview"]["definition"] == "v2-after-stale"
        approved = await svc.approve(approval_id, user=qa_lead)
        assert approved["status"] == "APPROVED"
    finally:
        async with open_bypass_session() as db:
            await db.execute(
                delete(ApprovalRequest).where(ApprovalRequest.resource_id == source_id)
            )
            await db.execute(
                delete(Caliber).where(
                    Caliber.key == key, Caliber.project_id.is_(None)
                )
            )
            await db.execute(delete(Caliber).where(Caliber.id == source_id))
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
    async with open_bypass_session() as db:
        from agent_eval.models.user import SysRole
        from agent_eval.models.workspace import ProjectMember

        runner_role_id = await db.scalar(
            select(SysRole.id).where(SysRole.code == "PROJECT_RUNNER")
        )
        assert runner_role_id is not None
        db.add(
            ProjectMember(
                project_id=dev_info.id,
                user_id=applicant_id,
                role_id=int(runner_role_id),
            )
        )
        await db.commit()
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
            from agent_eval.models.workspace import ProjectMember

            await db.execute(
                delete(ProjectMember).where(ProjectMember.user_id == applicant_id)
            )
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
            db,
            qa_lead_id,
            user_defn,
            project_id=None,
            domain_id=None,
            owner_user_id=qa_lead_id,
        )
        assert not await user_has_permission(
            db,
            qa_lead_id,
            user_defn,
            project_id=None,
            domain_id=None,
            owner_user_id=qa_lead_id + 1,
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


@pytest.mark.postgres_rls
async def test_approval_request_rls_four_operation_matrix() -> None:
    """P1-09：低权限 billingqa_app 下的 INSERT/SELECT/UPDATE/DELETE 跨租户矩阵。"""
    from sqlalchemy import delete, update

    admin_id = await _user_id("admin")
    other_id = await _user_id("bill_qa_lead")
    dev_project = await _project(DEV_CODE)
    qa_project = await _project(QA_CODE)
    suffix = uuid.uuid4().hex[:10]
    project_row_id = None
    domain_row_id = None

    def _set_ctx(
        uid: int | None,
        pid: int | None = None,
        did: int | None = None,
        cwd: bool = False,
    ) -> list[object]:
        return [
            current_user_id_var.set(uid),
            current_project_id_var.set(pid),
            current_domain_id_var.set(did),
            can_write_domain_var.set(cwd),
        ]

    def _reset(tokens: list[object]) -> None:
        current_user_id_var.reset(tokens[0])
        current_project_id_var.reset(tokens[1])
        current_domain_id_var.reset(tokens[2])
        can_write_domain_var.reset(tokens[3])

    try:
        # INSERT：本人上下文放行；伪造他人 requested_by_id 被 WITH CHECK 拒绝。
        tokens = _set_ctx(admin_id)
        try:
            async with SessionLocal() as db:
                row = ApprovalRequest(
                    kind="ASSET_PUBLISH",
                    category="ASSET",
                    status="PENDING",
                    target_scope="PROJECT",
                    source_project_id=int(dev_project.id),
                    target_project_id=int(qa_project.id),
                    resource_type="caliber",
                    resource_id=1,
                    requested_by_id=admin_id,
                    requested_by_name="rls_matrix_admin",
                    title="RLS matrix project row",
                    dedupe_key=f"RLS-MATRIX-P:{suffix}",
                )
                db.add(row)
                await db.commit()
                project_row_id = int(row.id)
        finally:
            _reset(tokens)

        tokens = _set_ctx(other_id)
        try:
            async with SessionLocal() as db:
                forged = ApprovalRequest(
                    kind="ASSET_PUBLISH",
                    category="ASSET",
                    status="PENDING",
                    target_scope="PROJECT",
                    requested_by_id=admin_id,
                    requested_by_name="rls_matrix_admin",
                    title="RLS matrix forged row",
                    dedupe_key=f"RLS-MATRIX-FORGED:{suffix}",
                )
                db.add(forged)
                with pytest.raises(DBAPIError):
                    await db.flush()
                await db.rollback()
        finally:
            _reset(tokens)

        # SELECT：无上下文 0；申请人 / 源项目 / 目标项目可见；无关用户 0。
        tokens = _set_ctx(None)
        try:
            async with SessionLocal() as db:
                count = int(
                    (await db.execute(
                        select(func.count()).select_from(ApprovalRequest).where(
                            ApprovalRequest.id == project_row_id
                        )
                    )).scalar_one()
                )
                assert count == 0
        finally:
            _reset(tokens)

        for uid, pid in (
            (admin_id, None),
            (other_id, int(dev_project.id)),
            (other_id, int(qa_project.id)),
        ):
            tokens = _set_ctx(uid, pid)
            try:
                async with SessionLocal() as db:
                    count = int(
                        (await db.execute(
                            select(func.count()).select_from(ApprovalRequest).where(
                                ApprovalRequest.id == project_row_id
                            )
                        )).scalar_one()
                    )
                    assert count == 1, (uid, pid)
            finally:
                _reset(tokens)

        # DOMAIN 分支：target_scope=DOMAIN 仅 can_write_domain='on' 且域匹配时可见。
        tokens = _set_ctx(admin_id)
        try:
            async with SessionLocal() as db:
                row = ApprovalRequest(
                    kind="ASSET_PUBLISH",
                    category="ASSET",
                    status="PENDING",
                    target_scope="DOMAIN",
                    target_domain_id=int(dev_project.domain_id),
                    resource_type="caliber",
                    resource_id=2,
                    requested_by_id=admin_id,
                    requested_by_name="rls_matrix_admin",
                    title="RLS matrix domain row",
                    dedupe_key=f"RLS-MATRIX-D:{suffix}",
                )
                db.add(row)
                await db.commit()
                domain_row_id = int(row.id)
        finally:
            _reset(tokens)

        for cwd, expected in ((True, 1), (False, 0)):
            tokens = _set_ctx(other_id, None, int(dev_project.domain_id), cwd)
            try:
                async with SessionLocal() as db:
                    count = int(
                        (await db.execute(
                            select(func.count()).select_from(ApprovalRequest).where(
                                ApprovalRequest.id == domain_row_id
                            )
                        )).scalar_one()
                    )
                    assert count == expected, cwd
            finally:
                _reset(tokens)

        # UPDATE：本人可改；无关用户 0 行；跨租户改写 requested_by_id 触发 WITH CHECK。
        tokens = _set_ctx(admin_id)
        try:
            async with SessionLocal() as db:
                result = await db.execute(
                    update(ApprovalRequest)
                    .where(ApprovalRequest.id == project_row_id)
                    .values(title="RLS matrix updated")
                )
                assert result.rowcount == 1
                await db.commit()
        finally:
            _reset(tokens)

        tokens = _set_ctx(other_id)
        try:
            async with SessionLocal() as db:
                result = await db.execute(
                    update(ApprovalRequest)
                    .where(ApprovalRequest.id == project_row_id)
                    .values(title="cross-tenant update")
                )
                assert result.rowcount == 0
                await db.rollback()
        finally:
            _reset(tokens)
        # 通过 source_project_id 可见旧行，但把参与人/项目全部改成不可见 → WITH CHECK 拒绝。
        tokens = _set_ctx(other_id, int(dev_project.id))
        try:
            async with SessionLocal() as db:
                with pytest.raises(DBAPIError):
                    await db.execute(
                        update(ApprovalRequest)
                        .where(ApprovalRequest.id == project_row_id)
                        .values(
                            requested_by_id=admin_id,
                            source_project_id=None,
                            target_project_id=None,
                        )
                    )
                await db.rollback()
        finally:
            _reset(tokens)

        # DELETE：无关用户 0 行；本人可删。
        tokens = _set_ctx(other_id)
        try:
            async with SessionLocal() as db:
                result = await db.execute(
                    delete(ApprovalRequest).where(
                        ApprovalRequest.id.in_([project_row_id, domain_row_id])
                    )
                )
                assert result.rowcount == 0
                await db.commit()
        finally:
            _reset(tokens)

        tokens = _set_ctx(admin_id)
        try:
            async with SessionLocal() as db:
                result = await db.execute(
                    delete(ApprovalRequest).where(
                        ApprovalRequest.id.in_([project_row_id, domain_row_id])
                    )
                )
                assert result.rowcount == 2
                await db.commit()
        finally:
            _reset(tokens)
    finally:
        async with open_bypass_session() as db:
            if project_row_id is not None:
                await db.execute(
                    delete(ApprovalRequest).where(ApprovalRequest.id == project_row_id)
                )
            if domain_row_id is not None:
                await db.execute(
                    delete(ApprovalRequest).where(ApprovalRequest.id == domain_row_id)
                )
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


async def _member_user(project_id: int, role_code: str) -> CurrentUser:
    from agent_eval.models.user import SysRole

    user_id = await _temp_user()
    async with open_bypass_session() as db:
        role_id = await db.scalar(select(SysRole.id).where(SysRole.code == role_code))
        assert role_id is not None
        db.add(
            ProjectMember(
                project_id=int(project_id),
                user_id=int(user_id),
                role_id=int(role_id),
            )
        )
        await db.commit()
    return CurrentUser(
        id=int(user_id),
        username=f"arch009_member_{user_id}",
        display_name="ARCH009 成员",
        roles=frozenset({role_code}),
        permissions=frozenset(),
        is_admin=False,
    )


async def _domain_member_user(domain_id: int, role_code: str) -> CurrentUser:
    from agent_eval.models.user import SysRole
    from agent_eval.models.workspace import DomainMember

    user_id = await _temp_user()
    async with open_bypass_session() as db:
        role_id = await db.scalar(select(SysRole.id).where(SysRole.code == role_code))
        assert role_id is not None
        db.add(
            DomainMember(
                domain_id=int(domain_id),
                user_id=int(user_id),
                role_id=int(role_id),
            )
        )
        await db.commit()
    return CurrentUser(
        id=int(user_id),
        username=f"arch009_domain_{user_id}",
        display_name="ARCH009 域成员",
        roles=frozenset({role_code}),
        permissions=frozenset(),
        is_admin=False,
    )


async def _create_asset_rows(dev: ProjectInfo, *, domain_scope: bool) -> dict[str, int]:
    from agent_eval.models.capability import Capability
    from agent_eval.models.prompt_template import PromptTemplate, PromptTemplateVersion
    from agent_eval.models.telemetry_provider import TelemetryProvider

    suffix = uuid.uuid4().hex[:8]
    scope = (
        {"project_id": None, "domain_id": int(dev.domain_id)}
        if domain_scope
        else {"project_id": int(dev.id), "domain_id": None}
    )
    async with open_bypass_session() as db:
        caliber = Caliber(
            key=f"ARCH009-CAL-{suffix}",
            name="ARCH009 口径",
            definition="v1",
            **scope,
        )
        capability = Capability(
            key=f"ARCH009-CAP-{suffix}",
            name="ARCH009 能力",
            kind="SQL",
            query_text="SELECT 1",
            status="DRAFT",
            **scope,
        )
        model = ModelConfig(
            code=f"ARCH009-MODEL-{suffix}",
            name="ARCH009 模型",
            role="JUDGE",
            base_url="https://api.example.com/v1",
            model_name="judge",
            api_key_encrypted=encrypt_value("secret") if not domain_scope else None,
            **scope,
        )
        telemetry = TelemetryProvider(
            code=f"ARCH009-TEL-{suffix}",
            name="ARCH009 底座",
            base_url="https://telemetry.example.com",
            **scope,
        )
        template = PromptTemplate(
            code=f"ARCH009-PROMPT-{suffix}",
            name="ARCH009 Prompt",
            template_type="LLM_JUDGE",
            current_version=1,
            **scope,
        )
        db.add_all([caliber, capability, model, telemetry, template])
        await db.flush()
        db.add(
            PromptTemplateVersion(
                template_id=template.id,
                version=1,
                content="hello {{question}}",
                variables=["question"],
                changelog="v1",
                **scope,
            )
        )
        await db.commit()
        return {
            "caliber": int(caliber.id),
            "capability": int(capability.id),
            "model_config": int(model.id),
            "telemetry_provider": int(telemetry.id),
            "prompt_template": int(template.id),
            "suffix": suffix,
        }


async def _cleanup_assets(dev: ProjectInfo, created: dict[str, int]) -> None:
    from agent_eval.models.capability import Capability
    from agent_eval.models.prompt_template import PromptTemplate, PromptTemplateVersion
    from agent_eval.models.telemetry_provider import TelemetryProvider

    ids = [
        created[key]
        for key in (
            "caliber",
            "capability",
            "model_config",
            "telemetry_provider",
            "prompt_template",
        )
    ]
    async with open_bypass_session() as db:
        await db.execute(
            delete(ApprovalRequest).where(
                ApprovalRequest.resource_type.in_(
                    [
                        "caliber",
                        "capability",
                        "model_config",
                        "telemetry_provider",
                        "prompt_template",
                    ]
                ),
                ApprovalRequest.resource_id.in_(ids),
            )
        )
        await db.execute(
            delete(PromptTemplateVersion).where(
                PromptTemplateVersion.template_id == created["prompt_template"]
            )
        )
        await db.execute(delete(PromptTemplate).where(PromptTemplate.id == created["prompt_template"]))
        await db.execute(delete(TelemetryProvider).where(TelemetryProvider.id == created["telemetry_provider"]))
        await db.execute(delete(ModelConfig).where(ModelConfig.id == created["model_config"]))
        await db.execute(delete(Capability).where(Capability.id == created["capability"]))
        await db.execute(delete(Caliber).where(Caliber.id == created["caliber"]))
        await db.commit()


async def test_asset_submit_requires_module_write_and_scope_permissions() -> None:
    dev = await _project_info(DEV_CODE)
    viewer = await _member_user(int(dev.id), "PROJECT_VIEWER")
    # 正向路径必须使用“真实持写权成员”，而不是平台管理员：否则无法验证
    # ``spec.write_perm in perms`` 与 ``domain:asset_write`` 两条发起前提。
    writer = await _member_user(int(dev.id), "PROJECT_MAINTAINER")
    domain_lead = await _domain_member_user(int(dev.domain_id), "DOMAIN_QA_LEAD")
    svc = ApprovalService()
    stage_assets = await _create_asset_rows(dev, domain_scope=False)
    domain_assets = await _create_asset_rows(dev, domain_scope=True)
    try:
        for resource_type, resource_id in (
            (key, value)
            for key, value in stage_assets.items()
            if key != "suffix"
        ):
            with pytest.raises(ForbiddenError):
                await svc.submit(
                    kind="ASSET_PUBLISH",
                    payload={
                        "resource_type": resource_type,
                        "resource_id": resource_id,
                    },
                    user=viewer,
                    project=dev,
                )
            rows = await svc.submit(
                kind="ASSET_PUBLISH",
                payload={
                    "resource_type": resource_type,
                    "resource_id": resource_id,
                },
                user=writer,
                project=dev,
            )
            assert rows and rows[0].kind == "ASSET_PUBLISH"
        for resource_type, resource_id in (
            (key, value)
            for key, value in domain_assets.items()
            if key != "suffix"
        ):
            with pytest.raises(ForbiddenError):
                await svc.submit(
                    kind="ASSET_PROMOTE_PLATFORM",
                    payload={
                        "resource_type": resource_type,
                        "resource_id": resource_id,
                    },
                    user=viewer,
                    project=dev,
                )
            rows = await svc.submit(
                kind="ASSET_PROMOTE_PLATFORM",
                payload={
                    "resource_type": resource_type,
                    "resource_id": resource_id,
                },
                user=domain_lead,
                project=dev,
            )
            assert rows and rows[0].kind == "ASSET_PROMOTE_PLATFORM"
    finally:
        await _cleanup_assets(dev, stage_assets)
        await _cleanup_assets(dev, domain_assets)
        await _drop_user(viewer.id)
        await _drop_user(writer.id)
        await _drop_user(domain_lead.id)


async def test_asset_serve_url_loopback_and_prompt_content_stale() -> None:
    from agent_eval.models.prompt_template import PromptTemplate, PromptTemplateVersion

    dev = await _project_info(DEV_CODE)
    admin = await _admin()
    svc = ApprovalService()
    suffix = uuid.uuid4().hex[:8]
    loopback_id: int | None = None
    prompt_id: int | None = None
    approval_id: int | None = None
    try:
        async with open_bypass_session() as db:
            loopback = ModelConfig(
                code=f"ARCH009-LOOPBACK-{suffix}",
                name="回环模型",
                role="JUDGE",
                base_url="https://api.example.com/v1",
                serve_url="http://127.0.0.1:4096",
                model_name="judge",
                project_id=int(dev.id),
            )
            template = PromptTemplate(
                code=f"ARCH009-PROMPT2-{suffix}",
                name="Prompt stale",
                template_type="LLM_JUDGE",
                current_version=1,
                project_id=int(dev.id),
            )
            db.add_all([loopback, template])
            await db.flush()
            db.add(
                PromptTemplateVersion(
                    template_id=template.id,
                    version=1,
                    content="original-content",
                    variables=[],
                    changelog="v1",
                    project_id=int(dev.id),
                )
            )
            await db.commit()
            loopback_id = int(loopback.id)
            prompt_id = int(template.id)
        with pytest.raises(ValidationError):
            await svc.submit(
                kind="ASSET_PUBLISH",
                payload={"resource_type": "model_config", "resource_id": loopback_id},
                user=admin,
                project=dev,
            )
        rows = await svc.submit(
            kind="ASSET_PUBLISH",
            payload={"resource_type": "prompt_template", "resource_id": prompt_id},
            user=admin,
            project=dev,
        )
        approval_id = int(rows[0].id)
        detail = await svc.get_detail(approval_id, user=admin)
        assert detail["detail_json"]["source_preview"]["content"] == "original-content"
        async with open_bypass_session() as db:
            version_row = (
                await db.execute(
                    select(PromptTemplateVersion).where(
                        PromptTemplateVersion.template_id == prompt_id,
                        PromptTemplateVersion.version == 1,
                    )
                )
            ).scalar_one()
            version_row.content = "tampered-content"
            await db.commit()
            approval = await db.get(ApprovalRequest, approval_id)
            assert approval is not None
            assert await handler_for("ASSET_PUBLISH").stale(db, approval) is True
    finally:
        async with open_bypass_session() as db:
            if approval_id is not None:
                await db.execute(
                    delete(ApprovalRequest).where(ApprovalRequest.id == approval_id)
                )
            if prompt_id is not None:
                await db.execute(
                    delete(PromptTemplateVersion).where(
                        PromptTemplateVersion.template_id == prompt_id
                    )
                )
                await db.execute(
                    delete(PromptTemplate).where(PromptTemplate.id == prompt_id)
                )
            if loopback_id is not None:
                await db.execute(
                    delete(ModelConfig).where(ModelConfig.id == loopback_id)
                )
            await db.commit()


async def test_user_registration_submit_requires_platform_admin() -> None:
    dev = await _project_info(DEV_CODE)
    admin = await _admin()
    viewer = await _member_user(int(dev.id), "PROJECT_VIEWER")
    suffix = uuid.uuid4().hex[:8]
    async with open_bypass_session() as db:
        pending = SysUser(
            username=f"arch009_pending_{suffix}",
            username_lower=f"arch009_pending_{suffix}",
            display_name="待激活账号",
            password_hash="x",
            status="PENDING",
            must_change_password=False,
            token_version=1,
        )
        db.add(pending)
        await db.commit()
        pending_id = int(pending.id)
    svc = ApprovalService()
    approval_id: int | None = None
    try:
        with pytest.raises(ForbiddenError):
            await svc.submit(
                kind="USER_REGISTRATION",
                payload={"user_id": pending_id},
                user=viewer,
                project=dev,
            )
        rows = await svc.submit(
            kind="USER_REGISTRATION",
            payload={"user_id": pending_id},
            user=admin,
            project=dev,
        )
        approval_id = int(rows[0].id)
        assert rows[0].status == "PENDING"
    finally:
        async with open_bypass_session() as db:
            if approval_id is not None:
                await db.execute(
                    delete(ApprovalRequest).where(ApprovalRequest.id == approval_id)
                )
            await db.execute(delete(SysUser).where(SysUser.id == pending_id))
            await db.commit()
        await _drop_user(viewer.id)


async def test_env_share_rejections_and_base_url_stale() -> None:
    dev = await _project_info(DEV_CODE)
    svc = ApprovalService()
    viewer = await _member_user(int(dev.id), "PROJECT_VIEWER")
    runner = await _member_user(int(dev.id), "PROJECT_RUNNER")
    maintainer = await _member_user(int(dev.id), "PROJECT_MAINTAINER")
    suffix = uuid.uuid4().hex[:8]
    env_ids: list[int] = []
    approval_id: int | None = None
    try:
        async with open_bypass_session() as db:
            other_env = Environment(
                code=f"ARCH009-ENV-OTHER-{suffix}",
                name="他人环境",
                base_url="https://other.example.com",
                project_id=int(dev.id),
                visibility="PERSONAL",
                owner_user_id=int(runner.id),
            )
            viewer_env = Environment(
                code=f"ARCH009-ENV-VIEWER-{suffix}",
                name="只读成员环境",
                base_url="https://viewer.example.com",
                project_id=int(dev.id),
                visibility="PERSONAL",
                owner_user_id=int(viewer.id),
            )
            maintainer_env = Environment(
                code=f"ARCH009-ENV-MAINT-{suffix}",
                name="维护者环境",
                base_url="https://maint.example.com",
                project_id=int(dev.id),
                visibility="PERSONAL",
                owner_user_id=int(maintainer.id),
            )
            runner_env = Environment(
                code=f"ARCH009-ENV-RUN-{suffix}",
                name="可写成员环境",
                base_url="https://runner.example.com",
                project_id=int(dev.id),
                visibility="PERSONAL",
                owner_user_id=int(runner.id),
            )
            db.add_all([other_env, viewer_env, maintainer_env, runner_env])
            await db.commit()
            env_ids = [
                int(other_env.id),
                int(viewer_env.id),
                int(maintainer_env.id),
                int(runner_env.id),
            ]

        with pytest.raises(ForbiddenError):
            await svc.submit(
                kind="ENV_SHARE_IN_PROJECT",
                payload={"env_id": env_ids[0]},
                user=viewer,
                project=dev,
            )
        with pytest.raises(ForbiddenError):
            await svc.submit(
                kind="ENV_SHARE_IN_PROJECT",
                payload={"env_id": env_ids[1]},
                user=viewer,
                project=dev,
            )
        with pytest.raises(ValidationError):
            await svc.submit(
                kind="ENV_SHARE_IN_PROJECT",
                payload={"env_id": env_ids[2]},
                user=maintainer,
                project=dev,
            )
        rows = await svc.submit(
            kind="ENV_SHARE_IN_PROJECT",
            payload={"env_id": env_ids[3]},
            user=runner,
            project=dev,
        )
        approval_id = int(rows[0].id)
        async with open_bypass_session() as db:
            env = await db.get(Environment, env_ids[3])
            assert env is not None
            env.base_url = "https://runner-changed.example.com"
            await db.commit()
            approval = await db.get(ApprovalRequest, approval_id)
            assert approval is not None
            assert await handler_for("ENV_SHARE_IN_PROJECT").stale(db, approval) is True
    finally:
        async with open_bypass_session() as db:
            if approval_id is not None:
                await db.execute(
                    delete(ApprovalRequest).where(ApprovalRequest.id == approval_id)
                )
            if env_ids:
                await db.execute(delete(Environment).where(Environment.id.in_(env_ids)))
            await db.commit()
        for user in (viewer, runner, maintainer):
            await _drop_user(user.id)


async def test_approval_list_uses_detail_summary_and_pending_map_is_tenant_scoped() -> None:
    dev = await _project_info(DEV_CODE)
    admin = await _admin()
    requester_id = await _user_id("bill_qa_lead")
    suffix = uuid.uuid4().hex[:8]
    async with open_bypass_session() as db:
        row = ApprovalRequest(
            kind="JOIN_PROJECT",
            category="ACCESS",
            status="PENDING",
            target_scope="PROJECT",
            target_project_id=int(dev.id),
            target_domain_id=int(dev.domain_id),
            resource_type="project_member",
            requested_by_id=requester_id,
            requested_by_name="qa_lead",
            title="入项申请",
            detail_json={
                "requested_role_id": 7,
                "requested_role_code": "PROJECT_RUNNER",
                "requested_role_name": "执行者",
                "approved_role_id": 7,
                "approved_role_code": "PROJECT_RUNNER",
                "secret_token": "should-not-leak",
            },
            dedupe_key=f"LIST-SUMMARY:{suffix}",
        )
        pending_map_row = ApprovalRequest(
            kind="ASSET_PUBLISH",
            category="ASSET",
            status="PENDING",
            target_scope="DOMAIN",
            target_domain_id=int(dev.domain_id),
            resource_type="caliber",
            resource_id=987654321,
            requested_by_id=requester_id,
            requested_by_name="qa_lead",
            title="资产发布",
            dedupe_key=f"PENDING-MAP:{suffix}",
        )
        db.add_all([row, pending_map_row])
        await db.commit()
        approval_id = int(row.id)
        pending_map_id = int(pending_map_row.id)
    svc = ApprovalService()
    try:
        listing = await svc.list_approvals(
            user=admin, box="incoming", category="ACCESS", page_size=50
        )
        item = next(entry for entry in listing["items"] if entry["id"] == approval_id)
        assert "detail_json" not in item
        assert item["detail_summary"]["requested_role_code"] == "PROJECT_RUNNER"
        assert item["detail_summary"]["approved_role_code"] == "PROJECT_RUNNER"
        assert "should-not-leak" not in item["detail_summary"].values()
        summary = await svc.get_summary(user=admin)
        assert summary["by_category"]["ACCESS"] >= 1
        # 跨租户 / 无可见权限的用户拿不到 pending-map 行。
        outsider = await _member_user(int(dev.id), "PROJECT_VIEWER")
        try:
            mapped = await svc.get_pending_map(
                user=outsider,
                resource_type="caliber",
                resource_ids=[987654321],
            )
            assert mapped == {}
        finally:
            await _drop_user(outsider.id)
    finally:
        async with open_bypass_session() as db:
            await db.execute(
                delete(ApprovalRequest).where(
                    ApprovalRequest.id.in_([approval_id, pending_map_id])
                )
            )
            await db.commit()


async def test_summary_history_total_matches_history_box() -> None:
    """概览里的历史条数必须与历史箱列表 total 一致（同一口径，避免两处漂移）。"""
    admin = await _admin()
    svc = ApprovalService()
    baseline = (await svc.get_summary(user=admin))["history_total"]
    suffix = uuid.uuid4().hex[:8]
    async with open_bypass_session() as db:
        row = ApprovalRequest(
            kind="ASSET_PUBLISH",
            category="ASSET",
            status=ApprovalStatus.APPROVED.value,
            target_scope="DOMAIN",
            resource_type="caliber",
            resource_id=987600000 + int(suffix, 16) % 1000,
            requested_by_id=int(admin.id),
            requested_by_name="admin",
            title="历史条数口径校验",
            dedupe_key=f"HISTORY-TOTAL:{suffix}",
        )
        db.add(row)
        await db.commit()
        approval_id = int(row.id)
    try:
        summary = await svc.get_summary(user=admin)
        history = await svc.list_approvals(user=admin, box="history", page_size=1)
        assert summary["history_total"] == baseline + 1
        assert summary["history_total"] == history["total"]
    finally:
        async with open_bypass_session() as db:
            await db.execute(
                delete(ApprovalRequest).where(ApprovalRequest.id == approval_id)
            )
            await db.commit()


async def test_expire_overdue_only_updates_pending_rows() -> None:
    from datetime import timedelta

    from agent_eval.db.base import now

    suffix = uuid.uuid4().hex[:8]
    requester_id = await _user_id("bill_qa_lead")
    async with open_bypass_session() as db:
        expired = ApprovalRequest(
            kind="ASSET_PUBLISH",
            category="ASSET",
            status="PENDING",
            target_scope="DOMAIN",
            target_domain_id=1,
            resource_type="caliber",
            resource_id=1,
            requested_by_id=requester_id,
            requested_by_name="qa_lead",
            title="过期扫描候选",
            expires_at=now() - timedelta(days=1),
            dedupe_key=f"EXPIRE:{suffix}",
        )
        approved = ApprovalRequest(
            kind="ASSET_PUBLISH",
            category="ASSET",
            status="APPROVED",
            target_scope="DOMAIN",
            target_domain_id=1,
            resource_type="caliber",
            resource_id=2,
            requested_by_id=requester_id,
            requested_by_name="qa_lead",
            title="已通过单据",
            expires_at=now() - timedelta(days=1),
            dedupe_key=None,
        )
        db.add_all([expired, approved])
        await db.commit()
        expired_id = int(expired.id)
        approved_id = int(approved.id)
    try:
        await ApprovalService().expire_overdue()
        async with open_bypass_session() as db:
            expired_row = await db.get(ApprovalRequest, expired_id)
            approved_row = await db.get(ApprovalRequest, approved_id)
            assert expired_row is not None and expired_row.status == "EXPIRED"
            assert approved_row is not None and approved_row.status == "APPROVED"
            assert approved_row.last_error is None
    finally:
        async with open_bypass_session() as db:
            await db.execute(
                delete(ApprovalRequest).where(
                    ApprovalRequest.id.in_([expired_id, approved_id])
                )
            )
            await db.commit()


async def test_asset_impact_matches_judge_model_ids_and_telemetry_provider() -> None:
    from agent_eval.models.environment import Environment
    from agent_eval.models.telemetry_provider import TelemetryProvider
    from agent_eval.models.test_case import TestCase
    from agent_eval.services.asset_collaboration import (
        MODEL_SPEC,
        TELEMETRY_SPEC,
        asset_impact,
    )

    dev = await _project_info(DEV_CODE)
    suffix = uuid.uuid4().hex[:8]
    async with open_bypass_session() as db:
        model = ModelConfig(
            code=f"ARCH009-IMPACT-MODEL-{suffix}",
            name="影响面模型",
            role="JUDGE",
            base_url="https://api.example.com/v1",
            model_name="judge",
            project_id=None,
            domain_id=int(dev.domain_id),
        )
        telemetry = TelemetryProvider(
            code=f"ARCH009-IMPACT-TEL-{suffix}",
            name="影响面底座",
            base_url="https://telemetry.example.com",
            project_id=None,
            domain_id=int(dev.domain_id),
        )
        env = Environment(
            code=f"ARCH009-IMPACT-ENV-{suffix}",
            name="影响面环境",
            base_url="https://env.example.com",
            project_id=int(dev.id),
            telemetry_provider_id=None,
        )
        db.add_all([model, telemetry, env])
        await db.flush()
        env.telemetry_provider_id = int(telemetry.id)
        case = TestCase(
            project_id=int(dev.id),
            code=f"ARCH009-IMPACT-CASE-{suffix}",
            name="影响面用例",
            case_type="SINGLE",
            status="ACTIVE",
            priority="P1",
            tags=["arch009"],
            query="q",
            expected_answer="a",
            grading_mode="LEGACY",
            input_type="CLEAR",
            current_version=1,
            created_by="arch009",
            updated_by="arch009",
            lineage_key=uuid.uuid4().hex,
            case_tier="DEV_WORKING",
            origin_type="MANUAL",
        )
        db.add(case)
        await db.flush()
        case.judge_model_ids = [int(model.id)]
        case.environment_id = int(env.id)
        await db.commit()
        model_id = int(model.id)
        telemetry_id = int(telemetry.id)
        case_id = int(case.id)
        env_id = int(env.id)
    try:
        async with open_bypass_session() as db:
            model_impact = await asset_impact(db, MODEL_SPEC, model_id)
            telemetry_impact = await asset_impact(db, TELEMETRY_SPEC, telemetry_id)
        assert model_impact["dev_cases"] >= 1
        assert telemetry_impact["total"] >= 1
    finally:
        async with open_bypass_session() as db:
            await db.execute(delete(TestCase).where(TestCase.id == case_id))
            await db.execute(delete(Environment).where(Environment.id == env_id))
            await db.execute(delete(TelemetryProvider).where(TelemetryProvider.id == telemetry_id))
            await db.execute(delete(ModelConfig).where(ModelConfig.id == model_id))
            await db.commit()


async def test_telemetry_publish_confirm_no_auth_enables_credentialless_target() -> None:
    """R2-P3-03：审批人显式确认免鉴权时，缺密底座可发布并启用。"""
    from agent_eval.models.telemetry_provider import TelemetryProvider
    from agent_eval.services.approvals.handlers.base import ReviewAction

    dev = await _project_info(DEV_CODE)
    reviewer = await _qa_lead()
    writer = await _member_user(int(dev.id), "PROJECT_MAINTAINER")
    suffix = uuid.uuid4().hex[:8]
    source_id: int | None = None
    approval_id: int | None = None
    try:
        async with open_bypass_session() as db:
            source = TelemetryProvider(
                code=f"ARCH009-NOAUTH-{suffix}",
                name="免鉴权底座",
                base_url="https://telemetry.example.com",
                project_id=int(dev.id),
            )
            db.add(source)
            await db.commit()
            source_id = int(source.id)
        rows = await ApprovalService().submit(
            kind="ASSET_PUBLISH",
            payload={
                "resource_type": "telemetry_provider",
                "resource_id": source_id,
            },
            user=writer,
            project=dev,
        )
        approval_id = int(rows[0].id)
        approved = await ApprovalService().approve(
            approval_id,
            user=reviewer,
            action=ReviewAction(confirm_no_auth=True),
        )
        assert approved["status"] == "APPROVED"
        async with open_bypass_session() as db:
            target = (
                await db.execute(
                    select(TelemetryProvider).where(
                        TelemetryProvider.code == f"ARCH009-NOAUTH-{suffix}",
                        TelemetryProvider.project_id.is_(None),
                        TelemetryProvider.domain_id == int(dev.domain_id),
                    )
                )
            ).scalar_one()
            assert target.is_active is True
    finally:
        async with open_bypass_session() as db:
            if approval_id is not None:
                await db.execute(
                    delete(ApprovalRequest).where(ApprovalRequest.id == approval_id)
                )
            await db.execute(
                delete(TelemetryProvider).where(
                    TelemetryProvider.code == f"ARCH009-NOAUTH-{suffix}"
                )
            )
            await db.commit()
        await _drop_user(writer.id)


async def test_expire_overdue_skips_rows_locked_by_concurrent_transaction() -> None:
    """R2-P2-05：并发持锁期间过期扫描必须 SKIP LOCKED，绝不覆写为 EXPIRED。"""
    from datetime import timedelta

    from agent_eval.db.base import now

    suffix = uuid.uuid4().hex[:8]
    requester_id = await _user_id("bill_qa_lead")
    async with open_bypass_session() as db:
        row = ApprovalRequest(
            kind="ASSET_PUBLISH",
            category="ASSET",
            status="PENDING",
            target_scope="DOMAIN",
            target_domain_id=1,
            resource_type="caliber",
            resource_id=1,
            requested_by_id=requester_id,
            requested_by_name="qa_lead",
            title="并发锁过期扫描候选",
            expires_at=now() - timedelta(days=1),
            dedupe_key=f"EXPIRE-LOCK:{suffix}",
        )
        db.add(row)
        await db.commit()
        row_id = int(row.id)
    try:
        async with open_bypass_session() as holder:
            locked = await holder.get(ApprovalRequest, row_id, with_for_update=True)
            assert locked is not None
            await ApprovalService().expire_overdue()
            async with open_bypass_session() as check:
                still_pending = await check.get(ApprovalRequest, row_id)
                assert still_pending is not None
                assert still_pending.status == "PENDING"
            await holder.rollback()
        # 释放行锁后，下一轮扫描才可以安全过期。
        await ApprovalService().expire_overdue()
        async with open_bypass_session() as db:
            expired = await db.get(ApprovalRequest, row_id)
            assert expired is not None and expired.status == "EXPIRED"
    finally:
        async with open_bypass_session() as db:
            await db.execute(delete(ApprovalRequest).where(ApprovalRequest.id == row_id))
            await db.commit()
