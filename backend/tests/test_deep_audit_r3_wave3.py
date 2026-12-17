"""DEEP_LOGIC_AUDIT_REPORT 修复 · Wave 3 复现测试：用例、审批、存储与通知边界闭环。

覆盖：D2-04 / D2-05 / D3-01 / D3-02 / D3-03 / D3-04 / D3-06 / D5-03 / D5-04 / D1-05（并发上限见 Wave 1）。
S-06 / S-12 / S-15 复核为刻意设计，不改代码（见 DEEP_LOGIC_FIX_REPORT）。
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy import delete, select

from agent_eval.core.config import settings
from agent_eval.core.context import CurrentUser
from agent_eval.core.exceptions import ConflictError, ValidationError
from agent_eval.core.permissions import ALL_PERMISSION_CODES
from agent_eval.db.base import now
from agent_eval.db.session import open_bypass_session
from agent_eval.main import app
from agent_eval.models.approval import ApprovalRequest
from agent_eval.models.case_workbench import CaseFieldDefinition
from agent_eval.models.enums import ApprovalKind, ApprovalStatus
from agent_eval.models.execution import ExecutionRecord
from agent_eval.models.notification import NotificationEvent
from agent_eval.models.test_case import TestCase as CaseModel
from agent_eval.models.test_case import TestCaseRevision
from agent_eval.models.user import SysAuditLog, SysPermission, SysRole, SysUser, sys_role_permission
from agent_eval.models.workspace import AgentDomain, DomainMember, Project, ProjectMember
from agent_eval.services.approvals import ApprovalService
from agent_eval.services.approvals.handlers import handler_for
from agent_eval.services.approvals.handlers.base import ReviewAction
from agent_eval.services.case_workbench.fields import validate_custom_fields
from agent_eval.services.notifications.catalog import all_event_defs, get_event_def
from agent_eval.services.storage.trace_store import trace_store

pytestmark = pytest.mark.asyncio

DEV_CODE = "ask-bill-dev"
PASSWORD = "Str0ng-Passw0rd!"


async def _admin() -> CurrentUser:
    async with open_bypass_session() as db:
        uid = await db.scalar(select(SysUser.id).where(SysUser.username == settings.admin_username))
    return CurrentUser(
        id=int(uid),
        username=settings.admin_username,
        display_name="管理员",
        roles=frozenset({"SYSTEM_ADMIN"}),
        permissions=frozenset(ALL_PERMISSION_CODES),
        is_admin=True,
    )


async def _admin_headers(client: httpx.AsyncClient, project_id: int | None = None) -> dict:
    resp = await client.post(
        "/auth/login",
        json={"username": settings.admin_username, "password": settings.admin_password},
    )
    assert resp.status_code == 200, resp.text
    headers = {"Authorization": f"Bearer {resp.json()['access_token']}"}
    if project_id is not None:
        headers["X-Project-Id"] = str(project_id)
    return headers


async def _project(code: str) -> Project:
    async with open_bypass_session() as db:
        return (await db.execute(select(Project).where(Project.code == code))).scalar_one()


async def _role(code: str) -> SysRole:
    async with open_bypass_session() as db:
        return (await db.execute(select(SysRole).where(SysRole.code == code))).scalar_one()


async def _temp_user(username: str) -> int:
    async with open_bypass_session() as db:
        row = SysUser(
            username=username,
            username_lower=username.lower(),
            display_name=username,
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
        await db.execute(delete(ProjectMember).where(ProjectMember.user_id == user_id))
        await db.execute(delete(DomainMember).where(DomainMember.user_id == user_id))
        await db.execute(delete(SysUser).where(SysUser.id == user_id))
        await db.commit()


async def _approval(**overrides: Any) -> int:
    base = {
        "kind": "JOIN_PROJECT",
        "category": "ACCESS",
        "status": "PENDING",
        "target_scope": "PROJECT",
        "resource_type": "project_member",
        "title": "R3 测试审批单",
        "requested_by_name": "r3",
        "dedupe_key": f"R3:{uuid.uuid4().hex[:10]}",
        "detail_json": {},
    }
    base.update(overrides)
    async with open_bypass_session() as db:
        row = ApprovalRequest(**base)
        db.add(row)
        await db.commit()
        return int(row.id)


async def _approval_row(approval_id: int) -> ApprovalRequest:
    async with open_bypass_session() as db:
        row = await db.get(ApprovalRequest, approval_id)
        assert row is not None
        await db.refresh(row)
        return row


async def _drop_approvals(*ids: int) -> None:
    async with open_bypass_session() as db:
        await db.execute(delete(ApprovalRequest).where(ApprovalRequest.id.in_(list(ids))))
        await db.commit()


# ---------------------------------------------------------------------- #
# D2-04：回滚 / 合流写回 custom_fields 必须按目标项目字段目录校验
# ---------------------------------------------------------------------- #
async def test_d2_04_validate_custom_fields_drop_unknown_prunes_only_unknown() -> None:
    project = await _project(DEV_CODE)
    stamp = uuid.uuid4().hex[:8]
    async with open_bypass_session() as db:
        db.add(
            CaseFieldDefinition(
                project_id=int(project.id),
                key=f"r3_note_{stamp}",
                label="备注",
                field_type="TEXT",
                required=False,
                applies_to="ALL",
            )
        )
        await db.commit()
    try:
        async with open_bypass_session() as db:
            pruned = await validate_custom_fields(
                db,
                {f"r3_note_{stamp}": "ok", "foreign_key": "x"},
                project_id=int(project.id),
                drop_unknown=True,
            )
            assert pruned == {f"r3_note_{stamp}": "ok"}, "目标项目未定义的键应被丢弃"
            with pytest.raises(ValidationError):
                await validate_custom_fields(
                    db,
                    {f"r3_note_{stamp}": "ok", "foreign_key": "x"},
                    project_id=int(project.id),
                )
            # 已定义键的值仍按类型 / 选项校验（不会因 drop_unknown 放宽）
            with pytest.raises(ValidationError):
                await validate_custom_fields(
                    db,
                    {f"r3_note_{stamp}": 123},
                    project_id=int(project.id),
                    drop_unknown=True,
                )
    finally:
        async with open_bypass_session() as db:
            await db.execute(
                delete(CaseFieldDefinition).where(CaseFieldDefinition.key == f"r3_note_{stamp}")
            )
            await db.commit()


async def _create_case(project_id: int, **overrides: Any) -> int:
    stamp = uuid.uuid4().hex[:8]
    async with open_bypass_session() as db:
        case = CaseModel(
            project_id=project_id,
            code=f"R3W3-{stamp}",
            name="R3 Wave3 用例",
            case_type="SINGLE",
            status="ACTIVE",
            current_version=1,
            **overrides,
        )
        db.add(case)
        await db.commit()
        return int(case.id)


async def _api_create_case(client: httpx.AsyncClient, headers: dict, **overrides: Any) -> int:
    """经 API 创建用例，保证 v1 快照带默认值（request_variables={} / judge_model_ids=[]）。"""
    payload: dict[str, Any] = {
        "code": f"R3W3-{uuid.uuid4().hex[:8]}",
        "name": "R3 Wave3 用例",
        "case_type": "SINGLE",
        "query": "本期账单总额是多少？",
        "expected_answer": "账单总额为 100.00 元",
        "grading_mode": "LEGACY",
        "input_type": "CLEAR",
    }
    payload.update(overrides)
    resp = await client.post("/cases", headers=headers, json=payload)
    assert resp.status_code in (200, 201), resp.text
    return int(resp.json()["id"])


async def test_d2_04_rollback_drops_unknown_custom_field_keys() -> None:
    from agent_eval.services.revision.snapshot import build_snapshot

    project = await _project(DEV_CODE)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as client:
        headers = await _admin_headers(client, int(project.id))
        case_id = await _api_create_case(client, headers)
    async with open_bypass_session() as db:
        case = await db.get(CaseModel, case_id)
        # v2：携带目标项目字段目录不认识的键
        case.custom_fields = {"r3_unknown_key": "x", "another_unknown": 1}
        case.current_version = 2
        db.add(
            TestCaseRevision(
                case_id=case_id,
                project_id=int(project.id),
                version=2,
                change_type="UPDATE",
                operator="pytest",
                summary="update",
                snapshot=build_snapshot(case),
            )
        )
        await db.commit()
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as client:
            headers = await _admin_headers(client, int(project.id))
            # 回滚到 v2 快照（含未知键）：必须被字段目录归一化丢弃
            resp = await client.post(f"/cases/{case_id}/rollback", headers=headers, json={"version": 2})
            assert resp.status_code == 200, resp.text
            custom = resp.json().get("custom_fields") or {}
            assert "r3_unknown_key" not in custom and "another_unknown" not in custom
    finally:
        async with open_bypass_session() as db:
            await db.execute(
                delete(TestCaseRevision).where(TestCaseRevision.case_id == case_id)
            )
            await db.execute(delete(CaseModel).where(CaseModel.id == case_id))
            await db.commit()


async def test_d2_04_merge_prune_keeps_known_keys_without_value_validation() -> None:
    """跨项目合流只做键归一：目标项目已定义但取值不在其选项内的键不得阻塞审批。"""
    from agent_eval.services.case_flow.service import _prune_custom_fields_for_target

    project = await _project(DEV_CODE)
    stamp = uuid.uuid4().hex[:8]
    async with open_bypass_session() as db:
        db.add(
            CaseFieldDefinition(
                project_id=int(project.id),
                key=f"r3_sel_{stamp}",
                label="区域",
                field_type="SELECT",
                options=[{"value": "A", "label": "A"}],
                required=False,
                applies_to="ALL",
            )
        )
        await db.commit()
    try:
        snapshot = {
            "case_type": "SINGLE",
            "custom_fields": {f"r3_sel_{stamp}": "Z", "foreign_key": "x"},
        }
        async with open_bypass_session() as db:
            await _prune_custom_fields_for_target(
                db, snapshot, project_id=int(project.id), case_type="SINGLE"
            )
        assert snapshot["custom_fields"] == {f"r3_sel_{stamp}": "Z"}
        # 回滚路径（validate_values=True）对已定义键的非法取值仍然 422
        async with open_bypass_session() as db:
            with pytest.raises(ValidationError):
                await validate_custom_fields(
                    db,
                    {f"r3_sel_{stamp}": "Z"},
                    project_id=int(project.id),
                    drop_unknown=True,
                )
    finally:
        async with open_bypass_session() as db:
            await db.execute(
                delete(CaseFieldDefinition).where(CaseFieldDefinition.key == f"r3_sel_{stamp}")
            )
            await db.commit()


# ---------------------------------------------------------------------- #
# D2-05：内容变更自动退回评审时清空 dataset_version
# ---------------------------------------------------------------------- #
async def test_d2_05_update_auto_return_clears_dataset_version() -> None:
    project = await _project(DEV_CODE)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://t/api/v1"
        ) as client:
            headers = await _admin_headers(client, int(project.id))
            case_id = await _api_create_case(client, headers)
            # 模拟「审批通过并冻结数据集」
            async with open_bypass_session() as db:
                case = await db.get(CaseModel, case_id)
                case.review_status = "APPROVED"
                case.dataset_version = "v2"
                await db.commit()
            resp = await client.put(
                f"/cases/{case_id}", headers=headers, json={"query": "完全不同的新问题"}
            )
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert body["review_status"] == "PENDING"
            assert body["dataset_version"] is None, "退回待评审的用例不得保留冻结数据集版本"
    finally:
        async with open_bypass_session() as db:
            await db.execute(delete(TestCaseRevision).where(TestCaseRevision.case_id == case_id))
            await db.execute(delete(CaseModel).where(CaseModel.id == case_id))
            await db.commit()


# ---------------------------------------------------------------------- #
# D3-01：直改成员关系路径统一收口在途 ACCESS 审批单
# ---------------------------------------------------------------------- #
async def test_d3_01_direct_membership_change_closes_pending_access_approvals() -> None:
    from agent_eval.services.workspaces.onboarding import (
        complete_pending_access_approvals,
        upsert_domain_member,
    )

    dev = await _project(DEV_CODE)
    domain = await _project(DEV_CODE)
    user_id = await _temp_user(f"r3_join_{uuid.uuid4().hex[:8]}")
    viewer = await _role("DOMAIN_VIEWER")
    join_p = await _approval(target_project_id=int(dev.id), requested_by_id=user_id, requested_by_name="u")
    join_d = await _approval(
        kind="JOIN_DOMAIN",
        target_scope="DOMAIN",
        target_domain_id=int(domain.domain_id),
        resource_type="domain_member",
        requested_by_id=user_id,
    )
    upgrade_d = await _approval(
        kind="UPGRADE_DOMAIN_ROLE",
        target_scope="DOMAIN",
        target_domain_id=int(domain.domain_id),
        resource_type="domain_member",
        requested_by_id=user_id,
        detail_json={"requested_role_id": int(viewer.id)},
    )
    admin = await _admin()
    try:
        async with open_bypass_session() as db:
            closed_project = await complete_pending_access_approvals(
                db, project_id=int(dev.id), user_id=user_id, reviewer=admin
            )
            await db.commit()
            # 域成员直改：upsert_domain_member 内部调用同一钩子，JOIN_DOMAIN 与
            # 已被覆盖的 UPGRADE_DOMAIN_ROLE 都应在同一事务内自动完结
            await upsert_domain_member(
                db,
                domain_id=int(domain.domain_id),
                user_id=user_id,
                role_id=int(viewer.id),
                actor=admin,
            )
            await db.commit()
        assert [row.id for row in closed_project] == [join_p]
        assert (await _approval_row(join_p)).status == ApprovalStatus.APPROVED.value
        assert (await _approval_row(join_d)).status == ApprovalStatus.APPROVED.value
        # 升级申请：直改后的角色已覆盖申请角色 → 自动完结
        assert (await _approval_row(upgrade_d)).status == ApprovalStatus.APPROVED.value
        async with open_bypass_session() as db:
            audits = (
                await db.execute(
                    select(SysAuditLog).where(
                        SysAuditLog.resource == "approval_request",
                        SysAuditLog.resource_id.in_([str(join_p), str(join_d)]),
                        SysAuditLog.action == "approval.approved",
                    )
                )
            ).scalars().all()
            assert len(audits) >= 2, "自动完结必须留下审批审计"
    finally:
        await _drop_approvals(join_p, join_d, upgrade_d)
        await _drop_user(user_id)


async def test_d3_01_member_removal_stales_pending_join_and_uncovered_upgrade() -> None:
    from agent_eval.services.workspaces.onboarding import complete_pending_access_approvals

    dev = await _project(DEV_CODE)
    user_id = await _temp_user(f"r3_rm_{uuid.uuid4().hex[:8]}")
    owner_role = await _role("PROJECT_OWNER")
    runner_role = await _role("PROJECT_RUNNER")
    join_p = await _approval(target_project_id=int(dev.id), requested_by_id=user_id)
    upgrade_p = await _approval(
        kind="UPGRADE_PROJECT_ROLE",
        target_project_id=int(dev.id),
        requested_by_id=user_id,
        detail_json={"requested_role_id": int(owner_role.id)},
    )
    # 另一张升级单：直改为 RUNNER（未覆盖申请的 OWNER）→ STALE
    uncovered_ticket = await _approval(
        kind="UPGRADE_PROJECT_ROLE",
        target_project_id=int(dev.id),
        requested_by_id=user_id,
        detail_json={"requested_role_id": int(owner_role.id)},
    )
    admin = await _admin()
    try:
        async with open_bypass_session() as db:
            closed = await complete_pending_access_approvals(
                db, project_id=int(dev.id), user_id=user_id, reviewer=admin, removed=True
            )
            await db.commit()
        assert {row.id for row in closed} == {join_p, upgrade_p, uncovered_ticket}
        assert (await _approval_row(join_p)).status == ApprovalStatus.STALE.value
        assert (await _approval_row(upgrade_p)).status == ApprovalStatus.STALE.value
        # 已移除后票据均终态；若重新出现（申请人重新提交）且直改角色未覆盖 → STALE
        uncovered2 = await _approval(
            kind="UPGRADE_PROJECT_ROLE",
            target_project_id=int(dev.id),
            requested_by_id=user_id,
            detail_json={"requested_role_id": int(owner_role.id)},
        )
        async with open_bypass_session() as db:
            rows = await complete_pending_access_approvals(
                db,
                project_id=int(dev.id),
                user_id=user_id,
                reviewer=admin,
                role_id=int(runner_role.id),
            )
            await db.commit()
        assert [row.id for row in rows] == [uncovered2]
        assert (await _approval_row(uncovered2)).status == ApprovalStatus.STALE.value
        await _drop_approvals(uncovered2)
    finally:
        await _drop_approvals(join_p, upgrade_p, uncovered_ticket)
        await _drop_user(user_id)


async def test_d3_01_access_handler_treats_existing_member_as_satisfied() -> None:
    dev = await _project(DEV_CODE)
    user_id = await _temp_user(f"r3_dup_{uuid.uuid4().hex[:8]}")
    runner = await _role("PROJECT_RUNNER")
    approval_id = await _approval(
        target_project_id=int(dev.id),
        requested_by_id=user_id,
        detail_json={"requested_role_id": int(runner.id)},
    )
    admin = await _admin()
    try:
        async with open_bypass_session() as db:
            db.add(ProjectMember(project_id=int(dev.id), user_id=user_id, role_id=int(runner.id)))
            await db.commit()
        result = await ApprovalService().approve(approval_id, user=admin)
        assert result["status"] == ApprovalStatus.APPROVED.value
        async with open_bypass_session() as db:
            members = (
                (await db.execute(select(ProjectMember).where(ProjectMember.user_id == user_id))).scalars().all()
            )
            assert len(members) == 1, "已是成员时不得重复写入成员行，也不得留下 PENDING 的 409"
    finally:
        await _drop_approvals(approval_id)
        await _drop_user(user_id)


# ---------------------------------------------------------------------- #
# D3-02：JOIN_* 审批路径补齐账号状态 / 系统管理员 / 目标活跃守卫
# ---------------------------------------------------------------------- #
async def test_d3_02_admin_join_approval_does_not_create_ghost_member_row() -> None:
    from agent_eval.core.context import ProjectInfo

    suffix = uuid.uuid4().hex[:8]
    async with open_bypass_session() as db:
        domain = AgentDomain(code=f"r3-{suffix}", name="R3 临时域", is_active=True)
        db.add(domain)
        await db.flush()
        project = Project(
            domain_id=int(domain.id),
            code=f"r3-{suffix}",
            name="R3 临时项目",
            stage="DEV",
            is_active=True,
        )
        db.add(project)
        await db.commit()
        project_id, domain_id = int(project.id), int(domain.id)
    admin = await _admin()
    runner = await _role("PROJECT_RUNNER")
    info = ProjectInfo(id=project_id, code=f"r3-{suffix}", stage="DEV", domain_id=domain_id)
    approval_id: int | None = None
    try:
        rows = await ApprovalService().submit(
            kind="JOIN_PROJECT",
            payload={"project_id": project_id, "requested_role_id": int(runner.id)},
            user=admin,
            project=info,
        )
        approval_id = int(rows[0].id)
        result = await ApprovalService().approve(
            approval_id, user=admin, action=ReviewAction(break_glass=True)
        )
        assert result["status"] == ApprovalStatus.APPROVED.value
        async with open_bypass_session() as db:
            ghost = (
                await db.execute(
                    select(ProjectMember).where(
                        ProjectMember.project_id == project_id,
                        ProjectMember.user_id == int(admin.id),
                    )
                )
            ).scalars().first()
            assert ghost is None, "系统管理员通过入组审批不得写入不可见且不可移除的成员行"
    finally:
        async with open_bypass_session() as db:
            if approval_id is not None:
                await db.execute(delete(ApprovalRequest).where(ApprovalRequest.id == approval_id))
            await db.execute(delete(Project).where(Project.id == project_id))
            await db.execute(delete(AgentDomain).where(AgentDomain.id == domain_id))
            await db.commit()


async def test_d3_02_access_stale_detects_admin_inactive_requester_and_inactive_target() -> None:
    dev = await _project(DEV_CODE)
    handler = handler_for(ApprovalKind.JOIN_PROJECT.value)
    admin = await _admin()
    user_id = await _temp_user(f"r3_stale_{uuid.uuid4().hex[:8]}")
    suffix = uuid.uuid4().hex[:8]
    async with open_bypass_session() as db:
        inactive_domain = AgentDomain(code=f"r3-{suffix}", name="R3 已停用域", is_active=False)
        db.add(inactive_domain)
        await db.commit()
        inactive_domain_id = int(inactive_domain.id)
    admin_ticket = await _approval(target_project_id=int(dev.id), requested_by_id=int(admin.id))
    user_ticket = await _approval(target_project_id=int(dev.id), requested_by_id=user_id)
    inactive_ticket = await _approval(
        kind="JOIN_DOMAIN",
        target_scope="DOMAIN",
        target_domain_id=inactive_domain_id,
        resource_type="domain_member",
        requested_by_id=user_id,
    )
    stale_event_ids: list[int] = []
    try:
        async with open_bypass_session() as db:
            # 系统管理员申请人不判 STALE（AUDIT-003 自申自审），改为通过但不写成员行
            assert await handler.stale(db, await db.get(ApprovalRequest, admin_ticket)) is False
            assert await handler.stale(db, await db.get(ApprovalRequest, user_ticket)) is False
            assert await handler.stale(db, await db.get(ApprovalRequest, inactive_ticket)) is True
        async with open_bypass_session() as db:
            user = await db.get(SysUser, user_id)
            user.status = "DISABLED"
            await db.commit()
        async with open_bypass_session() as db:
            assert await handler.stale(db, await db.get(ApprovalRequest, user_ticket)) is True
        # 审批时置为 STALE 而不是留下 PENDING 的 409
        with pytest.raises(ConflictError):
            await ApprovalService().approve(user_ticket, user=admin)
        assert (await _approval_row(user_ticket)).status == ApprovalStatus.STALE.value
        async with open_bypass_session() as db:
            stale_event_ids = [
                int(item)
                for item in (
                    await db.execute(
                        select(NotificationEvent.id).where(
                            NotificationEvent.resource_type == "approval_request",
                            NotificationEvent.resource_id.in_(
                                [str(user_ticket), str(inactive_ticket), str(admin_ticket)]
                            ),
                        )
                    )
                ).scalars().all()
            ]
    finally:
        await _drop_approvals(admin_ticket, user_ticket, inactive_ticket)
        await _drop_user(user_id)
        async with open_bypass_session() as db:
            if stale_event_ids:
                await db.execute(delete(NotificationEvent).where(NotificationEvent.id.in_(stale_event_ids)))
            await db.execute(delete(AgentDomain).where(AgentDomain.id == inactive_domain_id))
            await db.commit()


# ---------------------------------------------------------------------- #
# D3-03：approval.stale 注册并在置 STALE 时通知申请人
# ---------------------------------------------------------------------- #
def test_d3_03_approval_stale_registered_in_catalog() -> None:
    defn = get_event_def("approval.stale")
    assert defn is not None
    assert defn.scope == "USER"
    assert defn.default_level == "warning"


async def test_d3_03_stale_decision_notifies_requester() -> None:
    dev = await _project(DEV_CODE)
    admin = await _admin()
    user_id = await _temp_user(f"r3_notify_{uuid.uuid4().hex[:8]}")
    # 申请人在提交与审批之间被停用 → 审批时票据置为 STALE 并通知申请人
    ticket = await _approval(target_project_id=int(dev.id), requested_by_id=user_id)
    event_ids: list[int] = []
    try:
        async with open_bypass_session() as db:
            user = await db.get(SysUser, user_id)
            user.status = "DISABLED"
            await db.commit()
        with pytest.raises(ConflictError):
            await ApprovalService().approve(ticket, user=admin)
        assert (await _approval_row(ticket)).status == ApprovalStatus.STALE.value
        async with open_bypass_session() as db:
            events = (
                await db.execute(
                    select(NotificationEvent).where(
                        NotificationEvent.event_type == "approval.stale",
                        NotificationEvent.resource_id == str(ticket),
                    )
                )
            ).scalars().all()
            event_ids = [int(item.id) for item in events]
        assert events, "审批单置为 STALE 时必须通知申请人"
        assert events[0].owner_user_id == user_id
    finally:
        await _drop_approvals(ticket)
        await _drop_user(user_id)
        async with open_bypass_session() as db:
            if event_ids:
                await db.execute(delete(NotificationEvent).where(NotificationEvent.id.in_(event_ids)))
            await db.commit()


# ---------------------------------------------------------------------- #
# D3-04：incoming 列表与 can_review 对 ASSET_PUBLISH 使用同一谓词
# ---------------------------------------------------------------------- #
async def test_d3_04_approvable_scope_matches_can_review_for_asset_publish() -> None:
    dev = await _project(DEV_CODE)
    domain_id = int(dev.domain_id)
    suffix = uuid.uuid4().hex[:6].upper()
    user_id = await _temp_user(f"r3_asset_{suffix.lower()}")
    async with open_bypass_session() as db:
        owner_role = (await db.execute(select(SysRole).where(SysRole.code == "PROJECT_OWNER"))).scalar_one()
        role = SysRole(
            code=f"R3_DOMAIN_READONLY_{suffix}",
            name="R3 自定义域只读",
            is_system=False,
            status="ACTIVE",
            scope="DOMAIN",
            dev_role_id=None,
            qa_role_id=int(owner_role.id),
        )
        db.add(role)
        await db.flush()
        perm = (
            await db.execute(select(SysPermission).where(SysPermission.code == "domain:read"))
        ).scalar_one()
        await db.execute(sys_role_permission.insert().values(role_id=role.id, permission_id=perm.id))
        db.add(DomainMember(domain_id=domain_id, user_id=user_id, role_id=int(role.id)))
        await db.commit()
        role_id = int(role.id)
    user = CurrentUser(
        id=user_id,
        username=f"r3_asset_{suffix.lower()}",
        display_name="r3",
        roles=frozenset({f"R3_DOMAIN_READONLY_{suffix}"}),
        permissions=frozenset(),
        is_admin=False,
    )
    try:
        service = ApprovalService()
        async with open_bypass_session() as db:
            scope = await service._approvable_scope(db, user)
            can_manage = await service.can_review(
                db,
                SimpleNamespace(kind="ASSET_PUBLISH", target_domain_id=domain_id),
                user,
            )
        assert can_manage is False
        assert domain_id not in scope["asset_domains"], "列表不得展示审批人无权裁决的 ASSET_PUBLISH"
    finally:
        async with open_bypass_session() as db:
            await db.execute(delete(DomainMember).where(DomainMember.user_id == user_id))
            await db.execute(delete(sys_role_permission).where(sys_role_permission.c.role_id == role_id))
            await db.execute(delete(SysRole).where(SysRole.id == role_id))
            await db.commit()
        await _drop_user(user_id)


# ---------------------------------------------------------------------- #
# D3-06：直改用户状态完结注册审批时补写审计与通知
# ---------------------------------------------------------------------- #
async def test_d3_06_direct_activation_writes_audit_and_notifies() -> None:
    from agent_eval.services.auth.service import update_user

    suffix = uuid.uuid4().hex[:8]
    user_id: int | None = None
    async with open_bypass_session() as db:
        user = SysUser(
            username=f"r3_reg_{suffix}",
            username_lower=f"r3_reg_{suffix}",
            display_name="待审批注册",
            password_hash="x",
            status="PENDING",
            must_change_password=False,
            token_version=1,
        )
        db.add(user)
        await db.flush()
        db.add(
            ApprovalRequest(
                kind="USER_REGISTRATION",
                category="ACCESS",
                status="PENDING",
                target_scope="PLATFORM",
                resource_type="sys_user",
                resource_id=int(user.id),
                requested_by_id=int(user.id),
                requested_by_name=f"r3_reg_{suffix}",
                title="R3 注册审批",
                dedupe_key=f"R3-REG:{suffix}",
            )
        )
        await db.commit()
        user_id = int(user.id)
    admin = await _admin()
    event_ids: list[int] = []
    try:
        async with open_bypass_session() as db:
            await update_user(
                db, user_id=user_id, display_name=None, email=None, phone=None,
                status="ACTIVE", actor=admin,
            )
        async with open_bypass_session() as db:
            row = (
                await db.execute(select(ApprovalRequest).where(ApprovalRequest.resource_id == user_id))
            ).scalars().first()
            assert row is not None and row.status == ApprovalStatus.APPROVED.value
            audits = (
                await db.execute(
                    select(SysAuditLog).where(
                        SysAuditLog.resource == "approval_request",
                        SysAuditLog.resource_id == str(row.id),
                        SysAuditLog.action == "approval.approved",
                    )
                )
            ).scalars().all()
            assert audits, "自动完结的注册审批必须写入审批审计（时间线来源）"
            events = (
                await db.execute(
                    select(NotificationEvent).where(
                        NotificationEvent.event_type == "approval.approved",
                        NotificationEvent.resource_id == str(row.id),
                    )
                )
            ).scalars().all()
            event_ids = [int(item.id) for item in events]
        assert events, "注册用户必须收到 approval.approved 通知"
    finally:
        async with open_bypass_session() as db:
            if event_ids:
                await db.execute(delete(NotificationEvent).where(NotificationEvent.id.in_(event_ids)))
            if user_id is not None:
                await db.execute(delete(ApprovalRequest).where(ApprovalRequest.resource_id == user_id))
                await db.execute(delete(SysUser).where(SysUser.id == user_id))
            await db.commit()


# ---------------------------------------------------------------------- #
# D5-03：热删执行记录时同步删除冷盘 Trace（刷新入口守卫见 Wave 1）
# ---------------------------------------------------------------------- #
async def test_d5_03_execution_cleanup_removes_cold_trace_object() -> None:
    from agent_eval.services.maintenance.cleanup import CleanupService
    from agent_eval.services.maintenance.retention import RetentionPolicy

    project = await _project(DEV_CODE)
    case_id = await _create_case(int(project.id))
    async with open_bypass_session() as db:
        record = ExecutionRecord(
            project_id=int(project.id),
            project_stage="DEV",
            trace_uid=str(uuid.uuid4()),
            task_id=None,
            case_id=case_id,
            case_version=1,
            source="DEBUG",
            status="PASS",
            pass_flag=True,
            attempt_no=1,
            started_at=now() - timedelta(days=4000),
            finished_at=now() - timedelta(days=4000),
        )
        db.add(record)
        await db.flush()
        ref = await trace_store.write_turn_payload(
            project_id=int(project.id),
            execution_id=int(record.id),
            task_id=None,
            turn_index=1,
            payload={"turns": {"1": {"final_answer": "ok"}}},
        )
        record.trace_blob_ref = ref.ref
        await db.commit()
        execution_id = int(record.id)
    policy = RetentionPolicy(
        trace_retention_days=3650,
        execution_retention_days=3650,
        task_retention_days=3650,
        batch_size=100,
        max_batches_per_cycle=20,
        sleep_ms=0,
    )
    try:
        main_path = trace_store.root / ref.ref
        assert main_path.exists()
        async with open_bypass_session() as db:
            removed = await CleanupService(policy)._delete_execution_batch(
                db, now() - timedelta(days=3650)
            )
        assert removed >= 1
        assert not main_path.exists(), "删除热行前必须同步删除冷盘 Trace 对象，避免孤儿"
        async with open_bypass_session() as db:
            assert await db.get(ExecutionRecord, execution_id) is None
    finally:
        await trace_store.delete_execution_trace(project_id=int(project.id), ref=ref.ref)
        async with open_bypass_session() as db:
            await db.execute(delete(ExecutionRecord).where(ExecutionRecord.id == execution_id))
            await db.execute(delete(CaseModel).where(CaseModel.id == case_id))
            await db.commit()


# ---------------------------------------------------------------------- #
# D5-04：任务终态通知去重键加入运行实例维度
# ---------------------------------------------------------------------- #
async def _terminal_events(task_id: int) -> list[NotificationEvent]:
    async with open_bypass_session() as db:
        return list(
            (
                await db.execute(
                    select(NotificationEvent).where(
                        NotificationEvent.resource_type == "batch_task",
                        NotificationEvent.resource_id == str(task_id),
                    )
                )
            ).scalars().all()
        )


async def test_d5_04_terminal_notification_not_swallowed_across_runs() -> None:
    from agent_eval.models.task import BatchTask
    from agent_eval.services.engine.scheduler import emit_task_terminal_notification

    project = await _project(DEV_CODE)
    case_id = await _create_case(int(project.id))
    async with open_bypass_session() as db:
        task = BatchTask(
            project_id=int(project.id),
            code=f"R3-D504-{uuid.uuid4().hex[:6]}",
            name="D5-04 任务",
            status="FAILED",
            control_state="FAILED",
            case_ids=[case_id],
            total_cases=1,
            concurrency=1,
            schedule_type="IMMEDIATE",
            created_by="pytest",
            started_at=now() - timedelta(minutes=10),
            finished_at=now() - timedelta(minutes=9),
        )
        db.add(task)
        await db.commit()
        task_id = int(task.id)
    try:
        await emit_task_terminal_notification(task)
        await emit_task_terminal_notification(task)  # 同一终态重复触发：仍只有 1 条
        events = await _terminal_events(task_id)
        assert len(events) == 1
        assert events[0].event_uid == f"task-terminal:{task_id}:FAILED"
        # 失败重跑：新一轮产生新的执行记录并再次以 FAILED 收口
        async with open_bypass_session() as db:
            db.add(
                ExecutionRecord(
                    project_id=task.project_id,
                    project_stage="DEV",
                    trace_uid=str(uuid.uuid4()),
                    task_id=task_id,
                    case_id=case_id,
                    case_version=1,
                    source="RETRY",
                    status="ERROR",
                    pass_flag=False,
                    attempt_no=2,
                    started_at=now(),
                    finished_at=now(),
                )
            )
            await db.commit()
        await asyncio_sleep(0.05)
        task.finished_at = now()
        await emit_task_terminal_notification(task)
        events = await _terminal_events(task_id)
        assert len(events) == 2, "重跑后的第二次同终态通知不得被去重键吞掉"
        assert events[1].event_uid != events[0].event_uid
    finally:
        async with open_bypass_session() as db:
            await db.execute(
                delete(NotificationEvent).where(
                    NotificationEvent.resource_type == "batch_task",
                    NotificationEvent.resource_id == str(task_id),
                )
            )
            await db.execute(delete(ExecutionRecord).where(ExecutionRecord.task_id == task_id))
            await db.execute(delete(BatchTask).where(BatchTask.id == task_id))
            await db.execute(delete(CaseModel).where(CaseModel.id == case_id))
            await db.commit()


async def asyncio_sleep(seconds: float) -> None:

    await asyncio.sleep(seconds)


def test_catalog_approval_event_count() -> None:
    assert len([item for item in all_event_defs() if item.category == "APPROVAL"]) == 14
