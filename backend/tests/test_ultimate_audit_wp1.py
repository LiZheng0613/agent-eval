"""WP1 终极审查域 A（A-01..A-11）与域 B（B-01..B-10）回归测试。"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import delete, select, update

from agent_eval.api.v1 import cases as cases_api
from agent_eval.api.v1 import workspaces as workspaces_api
from agent_eval.core.context import CurrentUser, ProjectInfo, current_project_var
from agent_eval.core.crypto import encrypt_value
from agent_eval.core.exceptions import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    ValidationError,
)
from agent_eval.core.permissions import ALL_PERMISSION_CODES
from agent_eval.core.project_scope import domain_derived_role_ids
from agent_eval.core.rbac_hierarchy import (
    actor_domain_vector,
    can_manage_project_member,
    project_authority_vector,
)
from agent_eval.core.security import hash_password_async
from agent_eval.db.base import now
from agent_eval.db.session import open_bypass_session
from agent_eval.main import app
from agent_eval.models.approval import ApprovalRequest
from agent_eval.models.candidate import Caliber, CaseCandidate
from agent_eval.models.capability import DataSource
from agent_eval.models.enums import ApprovalKind, ApprovalStatus
from agent_eval.models.environment import Environment, EnvironmentVariable
from agent_eval.models.model_config import ModelConfig
from agent_eval.models.prompt_template import PromptTemplate, PromptTemplateVersion
from agent_eval.models.test_case import TestCase, TestCaseRevision
from agent_eval.models.user import (
    SysPermission,
    SysRole,
    SysUser,
    sys_role_permission,
    sys_user_role,
)
from agent_eval.models.workspace import (
    AgentDomain,
    DomainMember,
    Project,
    ProjectInvite,
    ProjectMember,
)
from agent_eval.schemas.case import CaseCreate
from agent_eval.services.approvals import ApprovalService
from agent_eval.services.approvals.handlers import handler_for
from agent_eval.services.approvals.handlers.asset import AssetHandler
from agent_eval.services.approvals.handlers.base import canonical_hash, redact_payload
from agent_eval.services.approvals.handlers.case_flow import CaseFlowHandler
from agent_eval.services.approvals.handlers.environment import EnvironmentHandler
from agent_eval.services.asset_collaboration import (
    DATASOURCE_SPEC,
    MODEL_SPEC,
    sync_upstream_asset,
)
from agent_eval.services.auth import service as auth_service
from agent_eval.services.case_flow import service as case_flow_service
from agent_eval.services.case_workbench.fields import _validate_label
from agent_eval.services.revision.snapshot import build_snapshot
from agent_eval.services.workspaces import access as workspace_access
from agent_eval.services.workspaces.onboarding import (
    complete_pending_access_approvals,
    token_eligible_project_ids_for_user,
)

pytestmark = pytest.mark.asyncio

DEV_CODE = "ask-bill-dev"
QA_CODE = "ask-bill-qa"


def _sfx() -> str:
    return uuid.uuid4().hex[:8]


async def _project_row(db, code: str = DEV_CODE) -> Project:
    row = await db.scalar(select(Project).where(Project.code == code))
    assert row is not None
    return row


async def _user_id(db, username: str) -> int:
    uid = await db.scalar(select(SysUser.id).where(SysUser.username == username))
    assert uid is not None
    assert isinstance(uid, int)
    return uid


async def _admin_user(db) -> CurrentUser:
    uid = await _user_id(db, "admin")
    return CurrentUser(
        id=uid,
        username="admin",
        display_name="admin",
        roles=frozenset({"SYSTEM_ADMIN"}),
        permissions=frozenset(ALL_PERMISSION_CODES),
        platform_permissions=frozenset(ALL_PERMISSION_CODES),
        is_admin=True,
    )


async def _qa_lead_user(db) -> CurrentUser:
    uid = await _scalar_id(db, select(SysUser.id).where(SysUser.username == "bill_qa_lead"))
    return CurrentUser(
        id=uid,
        username="bill_qa_lead",
        display_name="qa lead",
        roles=frozenset({"DOMAIN_QA_LEAD"}),
        permissions=frozenset(),
        is_admin=False,
    )


async def _scalar_id(db, stmt: Any) -> int:
    value = await db.scalar(stmt)
    assert value is not None
    return int(value)


async def _role_id(db, code: str) -> int:
    return await _scalar_id(db, select(SysRole.id).where(SysRole.code == code))


async def _permission_id(db, code: str) -> int:
    return await _scalar_id(db, select(SysPermission.id).where(SysPermission.code == code))


async def _new_user(
    db,
    *,
    prefix: str,
    password: str | None = None,
    status: str = "ACTIVE",
) -> SysUser:
    suffix = _sfx()
    username = f"{prefix}_{suffix}"
    user = SysUser(
        username=username,
        username_lower=username,
        display_name=username,
        password_hash=(
            await hash_password_async(password) if password is not None else "x"
        ),
        status=status,
        must_change_password=False,
        token_version=1,
    )
    db.add(user)
    await db.flush()
    return user


async def _new_case(
    db,
    *,
    project_id: int,
    code: str,
    name: str | None = None,
    query: str = "q",
    risk_level: str = "LOW",
    review_status: str = "NOT_REQUIRED",
    dataset_version: str | None = "v1",
    lineage_key: str | None = None,
    origin_type: str = "MANUAL",
    case_tier: str = "DEV_WORKING",
) -> TestCase:
    case = TestCase(
        project_id=project_id,
        code=code,
        name=name or code,
        case_type="SINGLE",
        status="ACTIVE",
        priority="P1",
        query=query,
        risk_level=risk_level,
        review_status=review_status,
        dataset_version=dataset_version,
        current_version=1,
        created_by="wp1-test",
        updated_by="wp1-test",
        lineage_key=lineage_key or uuid.uuid4().hex,
        origin_type=origin_type,
        case_tier=case_tier,
    )
    db.add(case)
    await db.flush()
    db.add(
        TestCaseRevision(
            case_id=case.id,
            project_id=project_id,
            version=1,
            change_type="CREATE",
            operator="wp1-test",
            summary="wp1 test setup",
            snapshot=build_snapshot(case),
        )
    )
    await db.flush()
    return case


async def _new_role(
    db,
    *,
    code: str,
    scope: str = "PROJECT",
    status: str = "ACTIVE",
    perms: tuple[str, ...] = (),
    dev_role_id: int | None = None,
    qa_role_id: int | None = None,
) -> SysRole:
    role = SysRole(
        code=code,
        name=code,
        scope=scope,
        status=status,
        is_system=False,
        dev_role_id=dev_role_id,
        qa_role_id=qa_role_id,
    )
    db.add(role)
    await db.flush()
    for perm_code in perms:
        pid = await _permission_id(db, perm_code)
        await db.execute(
            sys_role_permission.insert().values(role_id=role.id, permission_id=pid)
        )
    return role


@pytest.fixture
async def client():
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test/api/v1", timeout=60
        ) as http:
            resp = await http.post(
                "/auth/login", json={"username": "admin", "password": "admin123"}
            )
            assert resp.status_code == 200, resp.text
            http.headers["Authorization"] = f"Bearer {resp.json()['access_token']}"
            yield http


# --------------------------------------------------------------------------- #
# 域 A
# --------------------------------------------------------------------------- #
async def test_a01_member_mutation_rechecks_after_lock(monkeypatch) -> None:
    suffix = _sfx()
    async with open_bypass_session() as db:
        dev = await _project_row(db)
        dev_id = int(dev.id)
        admin = await _admin_user(db)
        viewer_id = await _role_id(db, "PROJECT_VIEWER")
        owner_id = await _role_id(db, "PROJECT_OWNER")
        admin_role_id = await _role_id(db, "SYSTEM_ADMIN")
        target_add = await _new_user(db, prefix=f"a01add_{suffix}")
        target_update = await _new_user(db, prefix=f"a01upd_{suffix}")
        target_delete = await _new_user(db, prefix=f"a01del_{suffix}")
        actor_user = await _new_user(db, prefix=f"a01actor_{suffix}")
        member_update = ProjectMember(
            project_id=dev_id, user_id=target_update.id, role_id=viewer_id
        )
        member_delete = ProjectMember(
            project_id=dev_id, user_id=target_delete.id, role_id=viewer_id
        )
        actor_member = ProjectMember(
            project_id=dev_id, user_id=actor_user.id, role_id=owner_id
        )
        db.add_all([member_update, member_delete, actor_member])
        await db.commit()
        target_add_id = int(target_add.id)
        target_update_id = int(target_update.id)
        target_delete_id = int(target_delete.id)
        member_update_id = int(member_update.id)
        member_delete_id = int(member_delete.id)
        actor_member_id = int(actor_member.id)
        actor_user_id = int(actor_user.id)

        orig_lock = workspaces_api.lock_user_rows_for_update

        async def _hook_add(session, *args, **kwargs):
            await orig_lock(session, *args, **kwargs)
            await session.execute(
                update(SysUser)
                .where(SysUser.id == target_add_id)
                .values(status="DISABLED")
            )
            await session.flush()

        monkeypatch.setattr(workspaces_api, "lock_user_rows_for_update", _hook_add)
        try:
            await workspaces_api.add_member(
                dev_id,
                workspaces_api.MemberCreate(
                    user_id=target_add_id, role_code="PROJECT_VIEWER"
                ),
                db=db,
                user=admin,
            )
            raise AssertionError("add_member should re-check ACTIVE status after lock")
        except NotFoundError:
            await db.rollback()
        assert (
            await db.scalar(
                select(ProjectMember.id).where(
                    ProjectMember.project_id == dev_id,
                    ProjectMember.user_id == target_add_id,
                )
            )
            is None
        )

        async def _hook_admin(session, *args, **kwargs):
            await session.execute(
                sys_user_role.insert().values(
                    user_id=target_update_id, role_id=admin_role_id
                )
            )
            await session.flush()
            await orig_lock(session, *args, **kwargs)

        monkeypatch.setattr(workspaces_api, "lock_user_rows_for_update", _hook_admin)
        try:
            await workspaces_api.update_member(
                dev_id,
                member_update_id,
                SimpleNamespace(role_code="PROJECT_RUNNER", role_id=None),
                db=db,
                user=admin,
            )
            raise AssertionError("update_member should reject newly promoted admin")
        except ForbiddenError:
            await db.rollback()
        role_after = await db.scalar(
            select(ProjectMember.role_id).where(ProjectMember.id == member_update_id)
        )
        assert role_after == viewer_id

        actor = CurrentUser(
            id=actor_user_id,
            username=f"a01actor_{suffix}",
            display_name="actor",
            roles=frozenset({"PROJECT_OWNER"}),
            permissions=frozenset(),
            platform_permissions=frozenset(),
            is_admin=False,
        )
        # 清理上一轮未提交的 sys_user_role（rollback 后 identity map 会过期）
        await db.execute(
            delete(sys_user_role).where(sys_user_role.c.user_id == target_update_id)
        )
        await db.commit()

        async def _hook_hierarchy(session, *args, **kwargs):
            await session.execute(
                update(ProjectMember)
                .where(ProjectMember.id == member_delete_id)
                .values(role_id=owner_id)
            )
            await session.flush()
            await orig_lock(session, *args, **kwargs)

        monkeypatch.setattr(
            workspaces_api, "lock_user_rows_for_update", _hook_hierarchy
        )
        try:
            await workspaces_api.delete_member(
                dev_id, member_delete_id, db=db, user=actor
            )
            raise AssertionError("delete_member should reject peer-level member")
        except (ForbiddenError, HTTPException):
            await db.rollback()
        assert (
            await db.scalar(
                select(ProjectMember.id).where(ProjectMember.id == member_delete_id)
            )
            is not None
        )

        await db.execute(
            delete(ProjectMember).where(
                ProjectMember.id.in_(
                    [member_update_id, member_delete_id, actor_member_id]
                )
            )
        )
        await db.commit()
        await db.execute(delete(SysUser).where(SysUser.id.in_([target_add_id, target_update_id, target_delete_id, actor_user_id])))
        await db.commit()


async def test_a02_disabled_derived_project_roles_ignored() -> None:
    suffix = _sfx()
    async with open_bypass_session() as db:
        dev = await _project_row(db)
        user = await _new_user(db, prefix=f"a02u_{suffix}")
        disabled_project = await _new_role(
            db,
            code=f"A02_PROJECT_{suffix}",
            scope="PROJECT",
            status="DISABLED",
            perms=("project:members:manage",),
        )
        domain_role = await _new_role(
            db,
            code=f"A02_DOMAIN_{suffix}",
            scope="DOMAIN",
            status="ACTIVE",
            perms=("domain:members:manage",),
            dev_role_id=int(disabled_project.id),
            qa_role_id=int(disabled_project.id),
        )
        db.add(
            DomainMember(
                domain_id=int(dev.domain_id),
                user_id=int(user.id),
                role_id=int(domain_role.id),
            )
        )
        await db.commit()

        assert (
            await domain_derived_role_ids(db, int(user.id), int(dev.domain_id), "DEV")
            == []
        )
        actor = CurrentUser(
            id=int(user.id),
            username=user.username,
            display_name=user.display_name,
            roles=frozenset({domain_role.code}),
            permissions=frozenset(),
            platform_permissions=frozenset(),
            is_admin=False,
        )
        _dom, dev_vec, qa_vec = await actor_domain_vector(db, actor, int(dev.domain_id))
        assert "project:members:manage" not in dev_vec
        assert "project:members:manage" not in qa_vec
        assert (
            await token_eligible_project_ids_for_user(db, int(user.id), {int(dev.id)})
            == set()
        )

        await db.execute(delete(DomainMember).where(DomainMember.user_id == user.id))
        await db.delete(domain_role)
        await db.delete(disabled_project)
        await db.delete(user)
        await db.commit()


async def test_a03_execute_locked_drift_rechecks_asset_env_case(monkeypatch) -> None:
    svc = ApprovalService()
    suffix = _sfx()

    async def _always_fresh(self, db, approval):
        return False

    async with open_bypass_session() as db:
        dev = await _project_row(db)
        qa = await _project_row(db, QA_CODE)
        admin = await _admin_user(db)
        reviewer = await _qa_lead_user(db)
        requester = await _new_user(db, prefix=f"a03req_{suffix}")

        # ---- 资产执行期漂移 ----
        caliber = Caliber(
            key=f"A03-CAL-{suffix}",
            name="A03 caliber",
            definition="v1",
            project_id=int(dev.id),
            domain_id=None,
        )
        db.add(caliber)
        await db.commit()
        rows = await svc.submit(
            kind="ASSET_PUBLISH",
            payload={"resource_type": "caliber", "resource_id": int(caliber.id)},
            user=admin,
            project=ProjectInfo(
                id=int(dev.id),
                code=dev.code,
                stage=dev.stage,
                domain_id=int(dev.domain_id),
            ),
        )
        asset_approval_id = int(rows[0].id)
        caliber.definition = "v2-drifted"
        await db.commit()
        monkeypatch.setattr(AssetHandler, "stale", _always_fresh)
        try:
            await svc.approve(asset_approval_id, user=reviewer)
            raise AssertionError("asset drift should be rejected at execute")
        except ConflictError:
            pass
        asset_row = await db.get(ApprovalRequest, asset_approval_id)
        assert asset_row is not None and asset_row.status == "STALE"
        assert (
            await db.scalar(
                select(Caliber.id).where(
                    Caliber.key == caliber.key, Caliber.project_id.is_(None)
                )
            )
            is None
        )

        # ---- 环境执行期漂移 ----
        env = Environment(
            code=f"A03-ENV-{suffix}",
            name="A03 env",
            base_url="https://example.com",
            project_id=int(dev.id),
            visibility="PERSONAL",
            owner_user_id=int(requester.id),
        )
        db.add(env)
        await db.flush()
        db.add(
            EnvironmentVariable(
                environment_id=int(env.id),
                key="TOKEN",
                is_secret=True,
                project_id=int(dev.id),
            )
        )
        env_handler = handler_for("ENV_SHARE_IN_PROJECT")
        env_approval = ApprovalRequest(
            kind="ENV_SHARE_IN_PROJECT",
            category="ASSET",
            status="PENDING",
            target_scope="PROJECT",
            source_domain_id=int(dev.domain_id),
            target_domain_id=int(dev.domain_id),
            source_project_id=int(dev.id),
            target_project_id=int(dev.id),
            resource_type="environment",
            resource_id=int(env.id),
            resource_code=env.code,
            source_hash=canonical_hash(await env_handler._fingerprint(db, env)),
            title="A03 env approval",
            requested_by_id=int(requester.id),
            requested_by_name=requester.username,
            dedupe_key=f"A03-ENV-{suffix}",
        )
        db.add(env_approval)
        await db.commit()
        env_approval_id = int(env_approval.id)
        env.base_url = "https://drifted.example.com"
        await db.commit()
        monkeypatch.setattr(EnvironmentHandler, "stale", _always_fresh)
        try:
            await svc.approve(env_approval_id, user=admin)
            raise AssertionError("environment drift should be rejected at execute")
        except ConflictError:
            pass
        await db.refresh(env_approval)
        assert env_approval.status == "STALE"
        await db.refresh(env)
        assert env.visibility == "PERSONAL"

        # ---- 用例执行期漂移 ----
        source_case = await _new_case(
            db,
            project_id=int(qa.id),
            code=f"A03-QA-{suffix}",
            case_tier="QA_BASELINE",
        )
        await db.commit()
        clean_snapshot = await case_flow_service._latest_snapshot(db, source_case)
        source_hash = canonical_hash(redact_payload(clean_snapshot))
        case_approval = ApprovalRequest(
            kind="CASE_TRANSFER",
            category="CASE",
            status="PENDING",
            target_scope="PROJECT",
            source_domain_id=int(qa.domain_id),
            target_domain_id=int(dev.domain_id),
            source_project_id=int(qa.id),
            target_project_id=int(dev.id),
            resource_type="test_case",
            resource_id=int(source_case.id),
            resource_code=source_case.code,
            source_version=1,
            source_hash=source_hash,
            title="A03 case drift",
            requested_by_id=int(requester.id),
            requested_by_name=requester.username,
            dedupe_key=f"A03-CASE-{suffix}",
            detail_json={
                "direction": "QA_TO_DEV",
                "action_type": "CREATE",
                "lineage_key": source_case.lineage_key,
                "source_candidate_id": None,
                "source_snapshot": clean_snapshot,
                "gate_report": {},
                "evidence_snapshot": None,
            },
        )
        db.add(case_approval)
        await db.commit()
        case_approval_id = int(case_approval.id)
        source_case.current_version = 2
        source_case.query = "drifted"
        await db.commit()
        monkeypatch.setattr(CaseFlowHandler, "stale", _always_fresh)
        try:
            await svc.approve(case_approval_id, user=admin)
            raise AssertionError("case drift should be rejected at execute")
        except ConflictError:
            pass
        await db.refresh(case_approval)
        assert case_approval.status == "STALE"
        assert (
            await db.scalar(
                select(TestCase.id).where(
                    TestCase.project_id == dev.id, TestCase.code == source_case.code
                )
            )
            is None
        )

        # cleanup
        await db.execute(
            delete(ApprovalRequest).where(
                ApprovalRequest.id.in_(
                    [asset_approval_id, env_approval_id, case_approval_id]
                )
            )
        )
        await db.execute(delete(Caliber).where(Caliber.id == caliber.id))
        await db.execute(
            delete(EnvironmentVariable).where(
                EnvironmentVariable.environment_id == env.id
            )
        )
        await db.execute(delete(Environment).where(Environment.id == env.id))
        await db.execute(
            delete(TestCaseRevision).where(
                TestCaseRevision.case_id == source_case.id
            )
        )
        await db.execute(delete(TestCase).where(TestCase.id == source_case.id))
        await db.execute(delete(SysUser).where(SysUser.id == requester.id))
        await db.commit()


async def test_a04_inactive_scope_blocks_resubmit_stale_and_execute(monkeypatch) -> None:
    svc = ApprovalService()
    suffix = _sfx()
    async with open_bypass_session() as db:
        dev = await _project_row(db)
        admin = await _admin_user(db)
        qa_lead = await _qa_lead_user(db)
        domain = await db.get(AgentDomain, int(dev.domain_id))
        assert domain is not None
        original_project_active = bool(dev.is_active)
        original_domain_active = bool(domain.is_active)
        approver = await _new_user(db, prefix=f"a04app_{suffix}")
        caliber = Caliber(
            key=f"A04-CAL-{suffix}",
            name="A04 caliber",
            definition="v1",
            project_id=int(dev.id),
            domain_id=None,
        )
        db.add(caliber)
        await db.commit()
        project_info = ProjectInfo(
            id=int(dev.id),
            code=dev.code,
            stage=dev.stage,
            domain_id=int(dev.domain_id),
        )
        try:
            rows = await svc.submit(
                kind="ASSET_PUBLISH",
                payload={"resource_type": "caliber", "resource_id": int(caliber.id)},
                user=admin,
                project=project_info,
            )
            approval_id = int(rows[0].id)
            dev.is_active = False
            row = await db.get(ApprovalRequest, approval_id)
            assert row is not None
            row.status = ApprovalStatus.STALE.value
            await db.commit()

            handler = handler_for("ASSET_PUBLISH")
            assert await handler.stale(db, row) is True
            try:
                await svc.resubmit(approval_id, user=admin)
                raise AssertionError("inactive project must block resubmit")
            except ConflictError:
                pass
            await db.refresh(row)
            assert row.status == ApprovalStatus.STALE.value

            # execute 期活跃态复核：stale 被绕过也不能向停用项目发布
            dev.is_active = True
            await db.commit()
            rows2 = await svc.submit(
                kind="ASSET_PUBLISH",
                payload={"resource_type": "caliber", "resource_id": int(caliber.id)},
                user=admin,
                project=project_info,
            )
            approval2_id = int(rows2[0].id)
            dev.is_active = False
            await db.commit()
            orig_stale = AssetHandler.stale
            monkeypatch.setattr(
                AssetHandler,
                "stale",
                lambda self, db_arg, approval: _async_false(db_arg, approval),
            )
            try:
                await svc.approve(approval2_id, user=qa_lead)
                raise AssertionError("inactive project must block execute")
            except ConflictError:
                pass
            row2 = await db.get(ApprovalRequest, approval2_id)
            assert row2 is not None
            await db.refresh(row2)
            assert row2.status == "STALE"
            assert (
                await db.scalar(
                    select(Caliber.id).where(
                        Caliber.key == caliber.key, Caliber.project_id.is_(None)
                    )
                )
                is None
            )
            monkeypatch.setattr(AssetHandler, "stale", orig_stale)

            # 业务域停用：JOIN_PROJECT prepare / stale 必须拒绝
            dev.is_active = True
            domain.is_active = False
            await db.commit()
            role_id = await _role_id(db, "PROJECT_RUNNER")
            join_row = SimpleNamespace(
                kind=ApprovalKind.JOIN_PROJECT.value,
                target_scope="PROJECT",
                target_project_id=int(dev.id),
                target_domain_id=int(domain.id),
                requested_by_id=int(approver.id),
            )
            from agent_eval.services.approvals.handlers.access import (
                _join_target_stale_reason,
            )

            assert await _join_target_stale_reason(db, join_row) is not None
            from agent_eval.services.approvals.handlers.access import AccessHandler

            with pytest.raises((ConflictError, NotFoundError, ValidationError)):
                await AccessHandler().prepare(
                    db,
                    kind="JOIN_PROJECT",
                    payload={"project_id": int(dev.id), "requested_role_id": role_id},
                    user=admin,
                    project=ProjectInfo(
                        id=int(dev.id),
                        code=dev.code,
                        stage=dev.stage,
                        domain_id=int(domain.id),
                    ),
                )
        finally:
            dev.is_active = original_project_active
            domain.is_active = original_domain_active
            await db.execute(
                delete(ApprovalRequest).where(
                    ApprovalRequest.requested_by_id == admin.id,
                    ApprovalRequest.resource_id == caliber.id,
                )
            )
            await db.execute(delete(Caliber).where(Caliber.id == caliber.id))
            await db.execute(delete(SysUser).where(SysUser.id == approver.id))
            await db.commit()


async def _async_false(_db, _approval) -> bool:
    return False


async def test_a05_cross_project_case_pat_visibility_withdraw_and_submit() -> None:
    svc = ApprovalService()
    suffix = _sfx()
    async with open_bypass_session() as db:
        dev = await _project_row(db)
        qa = await _project_row(db, QA_CODE)
        owner = await _new_user(db, prefix=f"a05u_{suffix}")
        other = await _new_user(db, prefix=f"a05o_{suffix}")

        row = ApprovalRequest(
            kind="CASE_TRANSFER",
            category="CASE",
            status="PENDING",
            target_scope="PROJECT",
            source_domain_id=int(dev.domain_id),
            target_domain_id=int(qa.domain_id),
            source_project_id=int(dev.id),
            target_project_id=int(qa.id),
            resource_type="test_case",
            resource_id=123456,
            title="A05 cross project",
            requested_by_id=int(owner.id),
            requested_by_name=owner.username,
            dedupe_key=f"A05-OWN-{suffix}",
        )
        foreign = ApprovalRequest(
            kind="CASE_TRANSFER",
            category="CASE",
            status="PENDING",
            target_scope="PROJECT",
            source_domain_id=int(dev.domain_id),
            target_domain_id=int(qa.domain_id),
            source_project_id=int(dev.id),
            target_project_id=int(qa.id),
            resource_type="test_case",
            resource_id=123457,
            title="A05 foreign",
            requested_by_id=int(other.id),
            requested_by_name=other.username,
            dedupe_key=f"A05-OTHER-{suffix}",
        )
        db.add_all([row, foreign])
        await db.commit()
        row_id, foreign_id = int(row.id), int(foreign.id)

        pat = CurrentUser(
            id=int(owner.id),
            username=owner.username,
            display_name=owner.display_name,
            roles=frozenset(),
            permissions=frozenset(),
            platform_permissions=frozenset(),
            is_admin=False,
            project_id=int(dev.id),
            token_scopes=frozenset(ALL_PERMISSION_CODES),
            is_pat=True,
            token_scope_type="PROJECT",
        )
        detail = await svc.get_detail(row_id, user=pat)
        assert detail["id"] == row_id
        listing = await svc.list_approvals(user=pat, box="outgoing", page_size=50)
        assert any(item["id"] == row_id for item in listing["items"])
        with pytest.raises(ForbiddenError):
            await svc.get_detail(foreign_id, user=pat)
        with pytest.raises(ForbiddenError):
            svc._assert_token_project_scope(foreign, pat)
        withdrawn = await svc.withdraw(row_id, user=pat)
        assert withdrawn["status"] == "WITHDRAWN"

        # submit_existing：越出源项目范围必须拒绝，源项目在范围内放行
        handler_cls = CaseFlowHandler

        async def _fake_submit_existing(self, *args, **kwargs):
            return [
                SimpleNamespace(
                    status="APPROVED",
                    source_project_id=int(qa.id),
                    target_project_id=int(dev.id),
                )
            ]

        old_submit = handler_cls.submit_existing
        handler_cls.submit_existing = _fake_submit_existing
        try:
            with pytest.raises(ForbiddenError):
                await svc.submit(
                    kind="CASE_PROMOTION",
                    payload={},
                    user=pat,
                    project=ProjectInfo(
                        id=int(dev.id),
                        code=dev.code,
                        stage=dev.stage,
                        domain_id=int(dev.domain_id),
                    ),
                )

            async def _fake_in_scope(self, *args, **kwargs):
                return [
                    SimpleNamespace(
                        status="APPROVED",
                        source_project_id=int(dev.id),
                        target_project_id=int(qa.id),
                    )
                ]

            handler_cls.submit_existing = _fake_in_scope
            rows = await svc.submit(
                kind="CASE_PROMOTION",
                payload={},
                user=pat,
                project=ProjectInfo(
                    id=int(dev.id),
                    code=dev.code,
                    stage=dev.stage,
                    domain_id=int(dev.domain_id),
                ),
            )
            assert len(rows) == 1
        finally:
            handler_cls.submit_existing = old_submit

        await db.execute(
            delete(ApprovalRequest).where(ApprovalRequest.id.in_([row_id, foreign_id]))
        )
        await db.execute(
            delete(SysUser).where(SysUser.id.in_([owner.id, other.id]))
        )
        await db.commit()


async def test_a06_role_reference_bypass_and_historical_invites() -> None:
    suffix = _sfx()
    async with open_bypass_session() as db:
        dev = await _project_row(db)
        admin = await _admin_user(db)
        role_hist = await _new_role(
            db, code=f"A06_HIST_{suffix}", scope="PROJECT", perms=("case:read",)
        )
        invite = ProjectInvite(
            target_type="PROJECT",
            project_id=int(dev.id),
            domain_id=None,
            role_id=int(role_hist.id),
            code_prefix="A06H",
            code_hash=f"a06h-{suffix}",
            max_uses=1,
            used_count=0,
            revoked_at=now(),
            created_by=int(admin.id),
        )
        db.add(invite)
        await db.commit()
        summary = await auth_service.role_reference_summary(db, int(role_hist.id))
        assert summary["active_invites"] == 0
        await auth_service.delete_role(db, role_id=int(role_hist.id), actor=admin)
        assert await db.get(SysRole, int(role_hist.id)) is None
        assert await db.get(ProjectInvite, int(invite.id)) is None

        role_pending = await _new_role(
            db, code=f"A06_PEND_{suffix}", scope="PROJECT", perms=("case:read",)
        )
        requester = await _new_user(db, prefix=f"a06u_{suffix}")
        pending = ApprovalRequest(
            kind="JOIN_PROJECT",
            category="ACCESS",
            status="PENDING",
            target_scope="PROJECT",
            source_domain_id=int(dev.domain_id),
            target_domain_id=int(dev.domain_id),
            source_project_id=int(dev.id),
            target_project_id=int(dev.id),
            resource_type="project_member",
            requested_by_id=int(requester.id),
            requested_by_name=requester.username,
            title="A06 pending role reference",
            dedupe_key=f"A06-PEND-{suffix}",
            detail_json={
                "requested_role_id": int(role_pending.id),
                "requested_role_code": role_pending.code,
                "approved_role_id": int(role_pending.id),
            },
        )
        db.add(pending)
        await db.commit()
        summary2 = await auth_service.role_reference_summary(db, int(role_pending.id))
        assert summary2["pending_requests"] == 1
        with pytest.raises(ConflictError):
            await auth_service.delete_role(
                db, role_id=int(role_pending.id), actor=admin
            )
        await db.execute(delete(ApprovalRequest).where(ApprovalRequest.id == pending.id))
        await db.delete(role_pending)
        await db.delete(requester)
        await db.commit()


async def test_a07_domain_upgrade_auto_complete_uses_derived_snapshot() -> None:
    suffix = _sfx()
    async with open_bypass_session() as db:
        dev = await _project_row(db)
        admin = await _admin_user(db)
        requester = await _new_user(db, prefix=f"a07u_{suffix}")
        dev_lead_role_id = await _role_id(db, "DOMAIN_DEV_LEAD")
        qa_lead_role_id = await _role_id(db, "DOMAIN_QA_LEAD")
        approval = ApprovalRequest(
            kind="UPGRADE_DOMAIN_ROLE",
            category="ACCESS",
            status="PENDING",
            target_scope="DOMAIN",
            source_domain_id=int(dev.domain_id),
            target_domain_id=int(dev.domain_id),
            resource_type="domain_member",
            requested_by_id=int(requester.id),
            requested_by_name=requester.username,
            title="A07 domain upgrade",
            dedupe_key=f"A07-{suffix}",
            detail_json={
                "requested_role_id": dev_lead_role_id,
                "requested_role_code": "DOMAIN_DEV_LEAD",
                "approved_role_id": dev_lead_role_id,
            },
        )
        db.add(approval)
        await db.commit()
        rows = await complete_pending_access_approvals(
            db,
            domain_id=int(dev.domain_id),
            user_id=int(requester.id),
            reviewer=admin,
            role_id=qa_lead_role_id,
        )
        assert len(rows) == 1
        await db.refresh(approval)
        assert approval.status == ApprovalStatus.STALE.value
        assert rows[0].status == ApprovalStatus.STALE.value
        await db.execute(delete(ApprovalRequest).where(ApprovalRequest.id == approval.id))
        await db.delete(requester)
        await db.commit()


async def test_a08_disabled_role_member_listed_and_manageable() -> None:
    suffix = _sfx()
    async with open_bypass_session() as db:
        dev = await _project_row(db)
        owner_role_id = await _role_id(db, "PROJECT_OWNER")
        custom_role = await _new_role(
            db, code=f"A08_ROLE_{suffix}", scope="PROJECT", perms=("case:read",)
        )
        target = await _new_user(db, prefix=f"a08t_{suffix}")
        actor_user = await _new_user(db, prefix=f"a08a_{suffix}")
        db.add_all(
            [
                ProjectMember(
                    project_id=int(dev.id),
                    user_id=int(target.id),
                    role_id=int(custom_role.id),
                ),
                ProjectMember(
                    project_id=int(dev.id),
                    user_id=int(actor_user.id),
                    role_id=owner_role_id,
                ),
            ]
        )
        custom_role.status = "DISABLED"
        await db.commit()

        actor = CurrentUser(
            id=int(actor_user.id),
            username=actor_user.username,
            display_name=actor_user.display_name,
            roles=frozenset({"PROJECT_OWNER"}),
            permissions=frozenset(),
            platform_permissions=frozenset(),
            is_admin=False,
        )
        assert await can_manage_project_member(db, actor, dev, int(target.id)) is True
        is_admin, vec = await project_authority_vector(db, int(target.id), dev)
        assert is_admin is False and vec[1] == frozenset()
        listing = await workspaces_api.list_members(
            int(dev.id), db=db, user=actor
        )
        entry = next(
            item
            for item in listing["direct_members"]
            if item["user_id"] == int(target.id)
        )
        assert entry["can_manage"] is True

        await db.execute(
            delete(ProjectMember).where(
                ProjectMember.user_id.in_([target.id, actor_user.id])
            )
        )
        await db.delete(custom_role)
        await db.delete(target)
        await db.delete(actor_user)
        await db.commit()


async def test_a09_password_reset_and_change_revoke_invited_codes() -> None:
    suffix = _sfx()
    async with open_bypass_session() as db:
        dev = await _project_row(db)
        admin = await _admin_user(db)
        user = await _new_user(db, prefix=f"a09u_{suffix}", password="OldPass123!")
        invite_reset = ProjectInvite(
            target_type="PROJECT",
            project_id=int(dev.id),
            role_id=await _role_id(db, "PROJECT_VIEWER"),
            code_prefix="A09R",
            code_hash=f"a09r-{suffix}",
            max_uses=1,
            used_count=0,
            created_by=int(user.id),
        )
        invite_change = ProjectInvite(
            target_type="PROJECT",
            project_id=int(dev.id),
            role_id=await _role_id(db, "PROJECT_VIEWER"),
            code_prefix="A09C",
            code_hash=f"a09c-{suffix}",
            max_uses=1,
            used_count=0,
            created_by=int(user.id),
        )
        db.add_all([invite_reset, invite_change])
        await db.commit()

        await auth_service.reset_password(
            db, user_id=int(user.id), actor=admin
        )
        await db.refresh(invite_reset)
        assert invite_reset.revoked_at is not None
        # 恢复已知旧密码以测试自行改密路径
        await db.execute(
            update(SysUser)
            .where(SysUser.id == user.id)
            .values(password_hash=await hash_password_async("OldPass123!"))
        )
        await db.commit()
        await auth_service.change_password(
            db,
            user_id=int(user.id),
            old_password="OldPass123!",
            new_password="NewPass123!",
            actor=None,
        )
        await db.refresh(invite_change)
        assert invite_change.revoked_at is not None

        await db.execute(
            delete(ProjectInvite).where(
                ProjectInvite.id.in_([invite_reset.id, invite_change.id])
            )
        )
        await db.execute(delete(SysUser).where(SysUser.id == user.id))
        await db.commit()


async def test_a10_global_admin_token_discovers_workspaces_and_overview() -> None:
    async with open_bypass_session() as db:
        admin = await _admin_user(db)
        token_user = CurrentUser(
            id=admin.id,
            username=admin.username,
            display_name=admin.display_name,
            roles=frozenset(),
            permissions=frozenset({"case:read", "domain:read"}),
            platform_permissions=frozenset(),
            is_admin=True,
            token_scopes=frozenset({"case:read", "domain:read"}),
            is_pat=True,
            is_global_admin_token=True,
            token_scope_type="GLOBAL",
        )
        access = await workspace_access.resolve_workspace_access(db, token_user)
        assert access.rows
        assert all(row.domain_permissions <= frozenset({"domain:read"}) for row in access.rows)
        my = await workspaces_api.my_workspaces(
            include_inactive=False, db=db, user=token_user
        )
        assert my["domains"]
        project_perms = [
            set(project["permissions"])
            for domain in my["domains"]
            for project in domain["projects"]
        ]
        assert any("case:read" in perms for perms in project_perms)
        assert all("user:write" not in perms for perms in project_perms)
        projects = await workspaces_api.list_projects(db=db, user=token_user)
        assert projects
        overview = await workspaces_api._compute_domains_overview(db, token_user)
        assert overview["totals"]["projects"] > 0


async def test_a11_lock_after_recheck_admin_and_hierarchy(monkeypatch) -> None:
    suffix = _sfx()
    async with open_bypass_session() as db:
        admin = await _admin_user(db)
        admin_role_id = await _role_id(db, "SYSTEM_ADMIN")
        orig_lock = auth_service._lock_user_rows_for_update

        for operation in ("reset", "unlock", "profile"):
            target = await _new_user(
                db,
                prefix=f"a11{operation}_{suffix}",
                password="OldPass123!",
                status="LOCKED" if operation == "unlock" else "ACTIVE",
            )
            await db.commit()
            target_id = int(target.id)

            async def _hook(session, user_ids, _target_id=target_id, **kwargs):
                if _target_id in [int(item) for item in user_ids]:
                    await session.execute(
                        sys_user_role.insert().values(
                            user_id=_target_id, role_id=admin_role_id
                        )
                    )
                    await session.flush()
                await orig_lock(session, user_ids, **kwargs)

            monkeypatch.setattr(auth_service, "_lock_user_rows_for_update", _hook)
            try:
                if operation == "reset":
                    await auth_service.reset_password(
                        db, user_id=target_id, actor=admin
                    )
                elif operation == "unlock":
                    await auth_service.unlock_user(
                        db, user_id=target_id, actor=admin
                    )
                else:
                    await auth_service.update_user(
                        db,
                        user_id=target_id,
                        display_name="changed",
                        email=None,
                        phone=None,
                        status=None,
                        actor=admin,
                    )
                raise AssertionError(f"{operation} should reject concurrent admin promotion")
            except ConflictError:
                await db.rollback()
            monkeypatch.setattr(auth_service, "_lock_user_rows_for_update", orig_lock)
            await db.execute(
                delete(sys_user_role).where(sys_user_role.c.user_id == target_id)
            )
            await db.execute(delete(SysUser).where(SysUser.id == target_id))
            await db.commit()

        # 非管理员操作者层级变化：锁后目标获得与操作者相同的平台权限 → 403
        actor_user = await _new_user(db, prefix=f"a11actor_{suffix}")
        target = await _new_user(db, prefix=f"a11target_{suffix}")
        high_role = await _new_role(
            db,
            code=f"A11_HIGH_{suffix}",
            scope="PLATFORM",
            perms=("user:write",),
        )
        await db.commit()
        target_id = int(target.id)
        actor_user_id = int(actor_user.id)
        high_role_id = int(high_role.id)
        actor = CurrentUser(
            id=int(actor_user.id),
            username=actor_user.username,
            display_name=actor_user.display_name,
            roles=frozenset(),
            permissions=frozenset({"user:write"}),
            platform_permissions=frozenset({"user:write"}),
            is_admin=False,
        )

        async def _hook_hierarchy(session, user_ids, **kwargs):
            if target_id in [int(item) for item in user_ids]:
                await session.execute(
                    sys_user_role.insert().values(
                        user_id=target_id, role_id=high_role_id
                    )
                )
                await session.flush()
            await orig_lock(session, user_ids, **kwargs)

        monkeypatch.setattr(auth_service, "_lock_user_rows_for_update", _hook_hierarchy)
        try:
            await auth_service.reset_password(db, user_id=target_id, actor=actor)
            raise AssertionError("hierarchy change after lock must be rejected")
        except ForbiddenError:
            await db.rollback()
        monkeypatch.setattr(auth_service, "_lock_user_rows_for_update", orig_lock)
        await db.execute(
            delete(sys_user_role).where(sys_user_role.c.user_id == target_id)
        )
        await db.execute(
            delete(sys_role_permission).where(
                sys_role_permission.c.role_id == high_role_id
            )
        )
        await db.execute(delete(SysRole).where(SysRole.id == high_role_id))
        await db.execute(
            delete(SysUser).where(SysUser.id.in_([target_id, actor_user_id]))
        )
        await db.commit()


# --------------------------------------------------------------------------- #
# 域 B
# --------------------------------------------------------------------------- #
async def test_b01_high_risk_force_pending_all_modes_and_paths(client) -> None:
    suffix = _sfx()
    pure = CaseCreate(
        code=f"B01-PURE-{suffix}",
        name="pure",
        case_type="SINGLE",
        query="q",
        risk_level="HIGH",
    )
    assert pure.review_status == "PENDING"

    async with open_bypass_session() as db:
        dev = await _project_row(db)
        dev_id = int(dev.id)
        # _validate_merged_case 共享更新/导入路径
        case = TestCase(
            project_id=dev_id,
            code=f"B01-MERGE-{suffix}",
            name="merge",
            case_type="SINGLE",
            query="q",
            risk_level="LOW",
            review_status="NOT_REQUIRED",
            dataset_version="v1",
        )
        updates: dict[str, Any] = {"risk_level": "HIGH"}
        merged = {
            "name": "merge",
            "risk_level": "LOW",
            "review_status": "NOT_REQUIRED",
            "dataset_version": "v1",
            "query": "q",
        }
        merged.update(updates)
        cases_api._validate_merged_case(case, merged, updates)
        assert updates["review_status"] == "PENDING"
        assert updates["dataset_version"] is None
        assert updates["reviewed_by"] is None

    headers = {"X-Project-Id": str(dev_id)}
    code_create = f"B01-CREATE-{suffix}"
    resp = await client.post(
        "/cases",
        headers=headers,
        json={
            "code": code_create,
            "name": "high legacy",
            "case_type": "SINGLE",
            "query": "q",
            "risk_level": "HIGH",
            "grading_mode": "LEGACY",
        },
    )
    assert resp.status_code == 200, resp.text
    created = resp.json()
    case_ids = [int(created["id"])]
    assert created["review_status"] == "PENDING"
    assert created["dataset_version"] is None
    assert created["reviewed_by"] is None

    code_update = f"B01-UPDATE-{suffix}"
    resp_low = await client.post(
        "/cases",
        headers=headers,
        json={
            "code": code_update,
            "name": "low legacy",
            "case_type": "SINGLE",
            "query": "q",
            "risk_level": "LOW",
        },
    )
    assert resp_low.status_code == 200, resp_low.text
    low_id = int(resp_low.json()["id"])
    case_ids.append(low_id)
    resp_high = await client.put(
        f"/cases/{low_id}",
        headers=headers,
        json={"risk_level": "HIGH"},
    )
    assert resp_high.status_code == 200, resp_high.text
    body = resp_high.json()
    assert body["review_status"] == "PENDING"
    assert body["dataset_version"] is None
    assert body["reviewed_by"] is None

    cand_resp = await client.post(
        "/candidates",
        headers=headers,
        json={
            "raw_question": "候选高风险",
            "draft": {
                "case_type": "SINGLE",
                "query": "q",
                "name": "cand high",
                "risk_level": "HIGH",
            },
        },
    )
    assert cand_resp.status_code == 200, cand_resp.text
    cand_id = int(cand_resp.json()["id"])
    promote_code = f"B01-PROMOTE-{suffix}"
    promo = await client.post(
        f"/candidates/{cand_id}/promote",
        headers=headers,
        json={"code": promote_code, "name": "promoted high"},
    )
    assert promo.status_code == 200, promo.text
    promoted_case_id = int(promo.json()["case_id"])
    case_ids.append(promoted_case_id)
    promoted = await client.get(f"/cases/{promoted_case_id}", headers=headers)
    assert promoted.status_code == 200, promoted.text
    assert promoted.json()["review_status"] == "PENDING"
    assert promoted.json()["dataset_version"] is None
    assert promoted.json()["reviewed_by"] is None

    async with open_bypass_session() as db:
        await db.execute(
            delete(TestCaseRevision).where(TestCaseRevision.case_id.in_(case_ids))
        )
        await db.execute(delete(TestCase).where(TestCase.id.in_(case_ids)))
        await db.execute(delete(CaseCandidate).where(CaseCandidate.id == cand_id))
        await db.commit()


async def test_b02_cross_stage_update_high_risk_becomes_pending() -> None:
    suffix = _sfx()
    async with open_bypass_session() as db:
        dev = await _project_row(db)
        qa = await _project_row(db, QA_CODE)
        admin = await _admin_user(db)
        approver = await _new_user(db, prefix=f"b02req_{suffix}")
        await db.commit()
        approval_ids: list[int] = []
        case_ids: list[int] = []
        try:
            for direction in ("QA_TO_DEV", "DEV_TO_QA"):
                if direction == "QA_TO_DEV":
                    source_project, target_project = qa, dev
                    kind = ApprovalKind.CASE_TRANSFER.value
                    source_tier, target_tier = "QA_BASELINE", "DEV_WORKING"
                else:
                    source_project, target_project = dev, qa
                    kind = ApprovalKind.CASE_PROMOTION.value
                    source_tier, target_tier = "DEV_WORKING", "QA_BASELINE"
                lineage = uuid.uuid4().hex
                source = await _new_case(
                    db,
                    project_id=int(source_project.id),
                    code=f"B02-SRC-{direction[:2]}-{suffix}",
                    risk_level="HIGH",
                    review_status="PENDING",
                    dataset_version=None,
                    lineage_key=lineage,
                    case_tier=source_tier,
                )
                target = await _new_case(
                    db,
                    project_id=int(target_project.id),
                    code=f"B02-TGT-{direction[:2]}-{suffix}",
                    risk_level="LOW",
                    review_status="NOT_REQUIRED",
                    dataset_version="v1",
                    lineage_key=lineage,
                    case_tier=target_tier,
                )
                case_ids.extend([int(source.id), int(target.id)])
                snapshot = await case_flow_service._latest_snapshot(db, source)
                snapshot["risk_level"] = "HIGH"
                source_hash = canonical_hash(redact_payload(snapshot))
                approval = ApprovalRequest(
                    kind=kind,
                    category="CASE",
                    status="PENDING",
                    target_scope="PROJECT",
                    source_domain_id=int(source_project.domain_id),
                    target_domain_id=int(target_project.domain_id),
                    source_project_id=int(source_project.id),
                    target_project_id=int(target_project.id),
                    resource_type="test_case",
                    resource_id=int(source.id),
                    source_version=1,
                    source_hash=source_hash,
                    title=f"B02 {direction}",
                    requested_by_id=int(approver.id),
                    requested_by_name=approver.username,
                    dedupe_key=f"B02-{direction}-{suffix}",
                    detail_json={
                        "direction": direction,
                        "action_type": "UPDATE",
                        "lineage_key": lineage,
                        "source_candidate_id": None,
                        "source_snapshot": snapshot,
                        "gate_report": {"target_version_at_submit": 1},
                        "evidence_snapshot": None,
                        "target_case_id": int(target.id),
                    },
                )
                approval.target_case_id = int(target.id)
                db.add(approval)
                await db.commit()
                approval_ids.append(int(approval.id))
                await case_flow_service.approve_promotion(
                    int(approval.id),
                    project_id=int(target_project.id),
                    reviewer=admin,
                    comment="B02",
                )
                await db.refresh(target)
                assert target.risk_level == "HIGH"
                assert target.review_status == "PENDING"
                assert target.reviewed_by is None
                assert target.dataset_version is None
                rev = (
                    await db.execute(
                        select(TestCaseRevision).where(
                            TestCaseRevision.case_id == target.id,
                            TestCaseRevision.version == target.current_version,
                        )
                    )
                ).scalar_one()
                assert "风险等级 HIGH" in (rev.summary or "")
        finally:
            await db.execute(
                delete(ApprovalRequest).where(ApprovalRequest.id.in_(approval_ids))
            )
            await db.execute(
                delete(TestCaseRevision).where(TestCaseRevision.case_id.in_(case_ids))
            )
            await db.execute(delete(TestCase).where(TestCase.id.in_(case_ids)))
            await db.execute(delete(SysUser).where(SysUser.id == approver.id))
            await db.commit()


async def test_b03_explicit_dataset_version_null_requires_freeze() -> None:
    user_edit = CurrentUser(
        id=1,
        username="editor",
        display_name="editor",
        roles=frozenset(),
        permissions=frozenset({"case:update", "case:review"}),
        is_admin=False,
    )
    user_freeze = CurrentUser(
        id=2,
        username="freezer",
        display_name="freezer",
        roles=frozenset(),
        permissions=frozenset({"case:update", "case:freeze"}),
        is_admin=False,
    )
    existing = SimpleNamespace(
        dataset_version="v9", review_status="APPROVED", created_by="other"
    )
    with pytest.raises(ForbiddenError):
        cases_api._enforce_case_workflow_rbac(
            user_edit, {"dataset_version": None}, existing=existing
        )
    cases_api._enforce_case_workflow_rbac(
        user_freeze, {"dataset_version": None}, existing=existing
    )
    # 未变更不要求 freeze；新对象显式 null 也不代表冻结
    cases_api._enforce_case_workflow_rbac(
        user_edit, {"dataset_version": "v9"}, existing=existing
    )
    cases_api._enforce_case_workflow_rbac(
        user_edit, {"dataset_version": None}, existing=None
    )


async def test_b04_publish_to_domain_template_type_conflict(client) -> None:
    suffix = _sfx()
    async with open_bypass_session() as db:
        dev = await _project_row(db)
        dev_id = int(dev.id)
        domain_id = int(dev.domain_id)
        code = f"B04-TPL-{suffix}"
        source = PromptTemplate(
            code=code,
            name="source",
            template_type="USER_SIMULATOR",
            current_version=1,
            project_id=dev_id,
            domain_id=None,
            is_active=True,
        )
        target = PromptTemplate(
            code=code,
            name="target",
            template_type="LLM_JUDGE",
            current_version=1,
            project_id=None,
            domain_id=domain_id,
            is_active=True,
        )
        db.add_all([source, target])
        await db.flush()
        db.add_all(
            [
                PromptTemplateVersion(
                    template_id=int(source.id),
                    version=1,
                    content="source content",
                    variables=[],
                    project_id=dev_id,
                    domain_id=None,
                ),
                PromptTemplateVersion(
                    template_id=int(target.id),
                    version=1,
                    content="target content",
                    variables=[],
                    project_id=None,
                    domain_id=domain_id,
                ),
            ]
        )
        await db.commit()
        source_id, target_id = int(source.id), int(target.id)

    headers = {"X-Project-Id": str(dev_id)}
    resp = await client.post(
        f"/prompts/{source_id}/publish-to-domain",
        headers=headers,
        json={"overwrite_existing": True},
    )
    assert resp.status_code == 409, resp.text

    # 血缘父模板场景同样阻断
    async with open_bypass_session() as db:
        source_row = await db.get(PromptTemplate, source_id)
        assert source_row is not None
        source_row.forked_from_id = target_id
        await db.commit()
    resp2 = await client.post(
        f"/prompts/{source_id}/publish-to-domain",
        headers=headers,
        json={},
    )
    assert resp2.status_code == 409, resp2.text

    async with open_bypass_session() as db:
        await db.execute(
            delete(PromptTemplateVersion).where(
                PromptTemplateVersion.template_id.in_([source_id, target_id])
            )
        )
        await db.execute(
            delete(PromptTemplate).where(PromptTemplate.id.in_([source_id, target_id]))
        )
        await db.commit()


async def test_b05_sync_upstream_preserves_local_secrets_and_endpoints() -> None:
    suffix = _sfx()
    async with open_bypass_session() as db:
        dev = await _project_row(db)
        admin = await _admin_user(db)
        project_info = ProjectInfo(
            id=int(dev.id),
            code=dev.code,
            stage=dev.stage,
            domain_id=int(dev.domain_id),
        )
        model_code = f"B05-MODEL-{suffix}"
        upstream_model = ModelConfig(
            code=model_code,
            name="upstream v2",
            role="JUDGE",
            model_name="gpt-4o-mini",
            base_url="https://upstream.example/v1",
            api_key_encrypted=encrypt_value("UPSTREAM-KEY"),
            extra_params={"authorization": "upstream-raw", "upstream_new": "u2"},
            version=2,
            project_id=None,
            domain_id=int(dev.domain_id),
            is_active=True,
        )
        local_model = ModelConfig(
            code=model_code,
            name="local v1",
            role="JUDGE",
            model_name="gpt-4o-mini",
            base_url="https://local.example/v1",
            api_key_encrypted="LOCAL-CIPHERTEXT",
            serve_password_encrypted="LOCAL-SERVE",
            extra_params={"authorization": "LOCAL-AUTH", "local_only": "keep"},
            version=1,
            project_id=int(dev.id),
            domain_id=None,
            is_active=True,
        )
        db.add_all([upstream_model, local_model])
        await db.flush()
        local_model.forked_from_id = int(upstream_model.id)
        local_model.forked_from_version = 1

        ds_code = f"B05-DS-{suffix}"
        upstream_ds = DataSource(
            code=ds_code,
            name="upstream ds",
            kind="HTTP_API",
            endpoint_url="https://upstream-ds.example",
            auth_config={"token": "UPSTREAM-TOKEN"},
            version=2,
            project_id=None,
            domain_id=int(dev.domain_id),
            is_active=True,
        )
        local_ds = DataSource(
            code=ds_code,
            name="local ds",
            kind="HTTP_API",
            endpoint_url="https://local-ds.example",
            auth_config={"token": "LOCAL-TOKEN"},
            version=1,
            project_id=int(dev.id),
            domain_id=None,
            is_active=True,
        )
        db.add_all([upstream_ds, local_ds])
        await db.flush()
        local_ds.forked_from_id = int(upstream_ds.id)
        local_ds.forked_from_version = 1
        await db.commit()

        local_model_id, local_ds_id = int(local_model.id), int(local_ds.id)
        upstream_model_id, upstream_ds_id = int(upstream_model.id), int(upstream_ds.id)
        token = current_project_var.set(project_info)
        try:
            model_result = await sync_upstream_asset(
                db, MODEL_SPEC, local_model_id, admin
            )
            assert model_result["asset"].api_key_encrypted == "LOCAL-CIPHERTEXT"
            assert model_result["asset"].serve_password_encrypted == "LOCAL-SERVE"
            assert model_result["asset"].name == "upstream v2"
            extra = model_result["asset"].extra_params or {}
            assert extra["authorization"] == "LOCAL-AUTH"
            assert extra["local_only"] == "keep"
            assert extra["upstream_new"] == "u2"
            changed = set(model_result["changed_fields"])
            assert "api_key_encrypted" not in changed
            assert "serve_password_encrypted" not in changed

            ds_result = await sync_upstream_asset(
                db, DATASOURCE_SPEC, local_ds_id, admin
            )
            assert ds_result["asset"].endpoint_url == "https://local-ds.example"
            assert ds_result["asset"].auth_config == {"token": "LOCAL-TOKEN"}
            assert "endpoint_url" not in set(ds_result["changed_fields"])
            assert "auth_config" not in set(ds_result["changed_fields"])
        finally:
            current_project_var.reset(token)

        await db.execute(
            delete(ModelConfig).where(
                ModelConfig.id.in_([local_model_id, upstream_model_id])
            )
        )
        await db.execute(
            delete(DataSource).where(DataSource.id.in_([local_ds_id, upstream_ds_id]))
        )
        await db.commit()


async def test_b06_candidate_draft_validation_safe_create_and_remap() -> None:
    suffix = _sfx()
    with pytest.raises(ValidationError):
        case_flow_service.normalize_candidate_draft(
            {"case_type": "BOGUS"}, raw_question="q"
        )
    with pytest.raises(ValidationError):
        case_flow_service._probe_case_from_snapshot({"case_type": "BOGUS"}, 1)
    sanitized = case_flow_service.normalize_candidate_draft(
        {
            "case_type": "SINGLE",
            "query": "q",
            "name": "n",
            "origin_type": "MANUAL",
            "project_id": 999,
            "id": 888,
            "created_by": "evil",
            "reviewed_by": "evil",
        },
        raw_question="q",
    )
    assert sanitized is not None
    for forbidden in (
        "origin_type",
        "project_id",
        "id",
        "created_by",
        "reviewed_by",
    ):
        assert forbidden not in sanitized

    async with open_bypass_session() as db:
        dev = await _project_row(db)
        qa = await _project_row(db, QA_CODE)
        admin = await _admin_user(db)
        requester = await _new_user(db, prefix=f"b06req_{suffix}")
        await db.commit()
        case_code = f"B06-QA-{suffix}"
        source = await _new_case(
            db,
            project_id=int(qa.id),
            code=case_code,
            case_tier="QA_BASELINE",
        )
        await db.commit()

        # _gate_transfer_asset_integrity 拒绝非法 case_type
        bogus_case = TestCase(
            project_id=int(qa.id),
            code=f"B06-BAD-{suffix}",
            name="bogus",
            case_type="BOGUS",
            query="q",
            status="ACTIVE",
        )
        gate = await case_flow_service._gate_transfer_asset_integrity(
            db, bogus_case, qa, dev
        )
        assert gate["passed"] is False
        assert any("不支持的用例类型" in issue for issue in gate["issues"])

        # 审批 CREATE 仅白名单安全字段并成功合入
        clean_snapshot = await case_flow_service._latest_snapshot(db, source)
        malicious = dict(clean_snapshot)
        malicious.update(
            {
                "origin_type": "MANUAL",
                "case_tier": "QA_GOLDEN",
                "project_id": 999999,
                "id": 999999,
                "current_version": 99,
                "created_by": "evil",
                "updated_by": "evil",
                "upstream_case_id": 888888,
            }
        )
        approval = ApprovalRequest(
            kind=ApprovalKind.CASE_TRANSFER.value,
            category="CASE",
            status="PENDING",
            target_scope="PROJECT",
            source_domain_id=int(qa.domain_id),
            target_domain_id=int(dev.domain_id),
            source_project_id=int(qa.id),
            target_project_id=int(dev.id),
            resource_type="test_case",
            resource_id=int(source.id),
            resource_code=case_code,
            source_version=1,
            source_hash=canonical_hash(redact_payload(clean_snapshot)),
            title="B06 create",
            requested_by_id=int(requester.id),
            requested_by_name=requester.username,
            dedupe_key=f"B06-{suffix}",
            detail_json={
                "direction": "QA_TO_DEV",
                "action_type": "CREATE",
                "lineage_key": source.lineage_key,
                "source_candidate_id": None,
                "source_snapshot": malicious,
                "gate_report": {},
                "evidence_snapshot": None,
            },
        )
        db.add(approval)
        await db.commit()
        approval_id, _source_id = int(approval.id), int(source.id)
        outcome = await case_flow_service.approve_promotion(
            approval_id,
            project_id=int(dev.id),
            reviewer=admin,
            comment="B06 safe create",
        )
        target = await db.get(TestCase, int(outcome.target_case_id))
        assert target is not None
        assert target.project_id == int(dev.id)
        assert target.origin_type == "PULLED_FROM_QA"
        assert target.case_tier == "DEV_WORKING"
        assert target.current_version == 1
        assert target.created_by == admin.username
        assert target.updated_by == admin.username

        # _remap_references 拒绝跨域共享模板/模型
        other_domain = await db.scalar(
            select(AgentDomain).where(AgentDomain.id != dev.domain_id).limit(1)
        )
        if other_domain is None:
            other_domain = AgentDomain(
                code=f"b06d-{suffix}", name="other", is_active=True
            )
            db.add(other_domain)
            await db.flush()
        other_tpl = PromptTemplate(
            code=f"B06-OTHER-TPL-{suffix}",
            name="other tpl",
            template_type="USER_SIMULATOR",
            current_version=1,
            project_id=None,
            domain_id=int(other_domain.id),
            is_active=True,
        )
        platform_tpl = PromptTemplate(
            code=f"B06-PLATFORM-TPL-{suffix}",
            name="platform tpl",
            template_type="USER_SIMULATOR",
            current_version=1,
            project_id=None,
            domain_id=None,
            is_active=True,
        )
        db.add_all([other_tpl, platform_tpl])
        await db.commit()
        with pytest.raises(ValidationError):
            await case_flow_service._remap_references(
                db, {"simulator_template_id": int(other_tpl.id)}, int(dev.id)
            )
        remapped = await case_flow_service._remap_references(
            db, {"simulator_template_id": int(platform_tpl.id)}, int(dev.id)
        )
        assert remapped["simulator_template_id"] == int(platform_tpl.id)

        await db.execute(
            delete(TestCaseRevision).where(
                TestCaseRevision.case_id.in_(
                    [int(source.id), int(outcome.target_case_id)]
                )
            )
        )
        await db.execute(
            delete(TestCase).where(
                TestCase.id.in_([int(source.id), int(outcome.target_case_id)])
            )
        )
        await db.execute(delete(ApprovalRequest).where(ApprovalRequest.id == approval_id))
        await db.execute(
            delete(PromptTemplate).where(
                PromptTemplate.id.in_([int(other_tpl.id), int(platform_tpl.id)])
            )
        )
        await db.execute(delete(SysUser).where(SysUser.id == requester.id))
        await db.commit()


async def test_b07_stats_p_cache_invalidation_real_middleware(client) -> None:
    from agent_eval.core.cache import read_cache

    suffix = _sfx()
    async with open_bypass_session() as db:
        dev = await _project_row(db)
        dev_id = int(dev.id)
    before = await read_cache.get_epoch("stats_p", dev_id)
    code = f"B07-CASE-{suffix}"
    resp = await client.post(
        "/cases",
        headers={"X-Project-Id": str(dev_id)},
        json={
            "code": code,
            "name": "middleware stats",
            "case_type": "SINGLE",
            "query": "q",
        },
    )
    assert resp.status_code == 200, resp.text
    case_id = int(resp.json()["id"])
    after = await read_cache.get_epoch("stats_p", dev_id)
    assert after > before
    async with open_bypass_session() as db:
        await db.execute(
            delete(TestCaseRevision).where(TestCaseRevision.case_id == case_id)
        )
        await db.execute(delete(TestCase).where(TestCase.id == case_id))
        await db.commit()


async def test_b08_collect_caliber_keys_recurses_rule_config_dict() -> None:
    case = TestCase(
        project_id=1,
        code="B08",
        name="B08",
        case_type="SINGLE",
        query="q",
        expected_rules={
            "amounts": [{"label": "a", "value": 1, "caliber_key": "CAL-1"}],
            "counts": [{"label": "c", "value": 2, "source_ref": "SRC-2"}],
            "dates": ["2026-10"],
            "extra": {"nested": [{"caliber_key": "CAL-3", "source_ref": "SRC-4"}]},
        },
        answer_envelope={"must": [{"id": "f", "caliber_key": "CAL-5"}]},
        plan_spec={"facts": [{"source_ref": "SRC-6"}]},
    )
    keys = case_flow_service._collect_caliber_keys(case)
    assert set(keys) == {
        "CAL-1",
        "SRC-2",
        "CAL-3",
        "SRC-4",
        "CAL-5",
        "SRC-6",
    }


async def test_b09_tier_route_accepts_case_tier_golden_only_role(client) -> None:
    suffix = _sfx()
    async with open_bypass_session() as db:
        qa = await _project_row(db, QA_CODE)
        qa_id = int(qa.id)
        role = await _new_role(
            db,
            code=f"B09_TIER_{suffix}",
            scope="PROJECT",
            perms=("case:read", "case:tier_golden"),
        )
        user = await _new_user(
            db, prefix=f"b09u_{suffix}", password="TierPass123!"
        )
        db.add(
            ProjectMember(
                project_id=qa_id, user_id=int(user.id), role_id=int(role.id)
            )
        )
        case = await _new_case(
            db,
            project_id=qa_id,
            code=f"B09-CASE-{suffix}",
            case_tier="QA_BASELINE",
        )
        await db.commit()
        user_id, username, role_id, case_id = (
            int(user.id),
            user.username,
            int(role.id),
            int(case.id),
        )
    login = await client.post(
        "/auth/login",
        json={"username": username, "password": "TierPass123!"},
    )
    assert login.status_code == 200, login.text
    token = login.json()["access_token"]
    resp = await client.patch(
        f"/cases/{case_id}/tier",
        headers={
            "Authorization": f"Bearer {token}",
            "X-Project-Id": str(qa_id),
        },
        json={"tier": "QA_GOLDEN"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["case_tier"] == "QA_GOLDEN"

    async with open_bypass_session() as db:
        await db.execute(delete(ProjectMember).where(ProjectMember.user_id == user_id))
        await db.execute(
            delete(sys_role_permission).where(
                sys_role_permission.c.role_id == role_id
            )
        )
        await db.execute(delete(SysRole).where(SysRole.id == role_id))
        await db.execute(delete(SysUser).where(SysUser.id == user_id))
        await db.execute(
            delete(TestCaseRevision).where(TestCaseRevision.case_id == case_id)
        )
        await db.execute(delete(TestCase).where(TestCase.id == case_id))
        await db.commit()


async def test_b10_label_validation_casefold_and_disabled_suffix() -> None:
    with pytest.raises(ValidationError):
        _validate_label("prompt 覆写(json)")
    with pytest.raises(ValidationError):
        _validate_label("说明（已停用）")
    with pytest.raises(ValidationError):
        _validate_label("说明(已停用)")
    assert _validate_label("自定义字段A") == "自定义字段A"


# --------------------------------------------------------------------------- #
# WP4（Committer Review 13 项回归）
# --------------------------------------------------------------------------- #
async def test_wp4_a03_missing_asset_execute_marks_stale_not_notfound(
    monkeypatch,
) -> None:
    svc = ApprovalService()
    suffix = _sfx()

    async def _always_fresh(self, db, approval):
        return False

    async with open_bypass_session() as db:
        dev = await _project_row(db)
        admin = await _admin_user(db)
        requester = await _new_user(db, prefix=f"wp4a03req_{suffix}")
        await db.commit()
        approval = ApprovalRequest(
            kind=ApprovalKind.ASSET_PUBLISH.value,
            category="ASSET",
            status=ApprovalStatus.PENDING.value,
            target_scope="DOMAIN",
            source_domain_id=int(dev.domain_id),
            target_domain_id=int(dev.domain_id),
            source_project_id=int(dev.id),
            target_project_id=None,
            resource_type="caliber",
            resource_id=987654321,
            resource_code="missing-caliber",
            source_version=1,
            source_hash="deadbeef",
            title="WP4 A03 missing asset",
            requested_by_id=int(requester.id),
            requested_by_name=requester.username,
            dedupe_key=f"WP4-A03-{suffix}",
            detail_json={},
        )
        db.add(approval)
        await db.commit()
        approval_id = int(approval.id)
        try:
            monkeypatch.setattr(AssetHandler, "stale", _always_fresh)
            with pytest.raises(ConflictError):
                await svc.approve(approval_id, user=admin)
            await db.refresh(approval)
            assert approval.status == ApprovalStatus.STALE.value
        finally:
            await db.execute(
                delete(ApprovalRequest).where(ApprovalRequest.id == approval_id)
            )
            await db.execute(delete(SysUser).where(SysUser.id == requester.id))
            await db.commit()


async def test_wp4_a11_role_mutations_lock_before_reevaluating_actor(
    monkeypatch,
) -> None:
    suffix = _sfx()
    async with open_bypass_session() as db:
        admin_role_id = await _role_id(db, "SYSTEM_ADMIN")
        platform_member_id = await _role_id(db, "PLATFORM_MEMBER")
        target_roles = await _new_user(db, prefix=f"wp4a11roles_{suffix}")
        target_domain = await _new_user(db, prefix=f"wp4a11domain_{suffix}")
        await db.commit()
        roles_target_id = int(target_roles.id)
        domain_target_id = int(target_domain.id)
        orig_lock = auth_service._lock_user_rows_for_update

        async def _hook_promote(session, user_ids, _target=roles_target_id, **kwargs):
            if _target in [int(item) for item in user_ids]:
                await session.execute(
                    sys_user_role.insert().values(
                        user_id=_target, role_id=admin_role_id
                    )
                )
                await session.flush()
            await orig_lock(session, user_ids, **kwargs)

        actor = CurrentUser(
            id=900001,
            username=f"wp4a11actor_{suffix}",
            display_name="actor",
            roles=frozenset(),
            permissions=frozenset(ALL_PERMISSION_CODES),
            platform_permissions=frozenset({"user:write"}),
            is_admin=False,
        )
        monkeypatch.setattr(auth_service, "_lock_user_rows_for_update", _hook_promote)
        try:
            with pytest.raises(ForbiddenError):
                await auth_service.set_user_roles(
                    db,
                    user_id=roles_target_id,
                    role_ids=[platform_member_id],
                    actor=actor,
                )
        finally:
            await db.rollback()
        assert (
            await db.scalar(
                select(sys_user_role.c.user_id).where(
                    sys_user_role.c.user_id == roles_target_id
                )
            )
            is None
        )

        async def _hook_promote_domain(
            session, user_ids, _target=domain_target_id, **kwargs
        ):
            if _target in [int(item) for item in user_ids]:
                await session.execute(
                    sys_user_role.insert().values(
                        user_id=_target, role_id=admin_role_id
                    )
                )
                await session.flush()
            await orig_lock(session, user_ids, **kwargs)

        admin = await _admin_user(db)
        monkeypatch.setattr(
            auth_service, "_lock_user_rows_for_update", _hook_promote_domain
        )
        try:
            with pytest.raises(ConflictError):
                await auth_service.set_user_domain_roles(
                    db,
                    user_id=domain_target_id,
                    assignments=[],
                    actor=admin,
                )
        finally:
            await db.rollback()
        monkeypatch.setattr(auth_service, "_lock_user_rows_for_update", orig_lock)
        for uid in (roles_target_id, domain_target_id):
            await db.execute(
                delete(sys_user_role).where(sys_user_role.c.user_id == uid)
            )
        await db.execute(
            delete(SysUser).where(SysUser.id.in_([roles_target_id, domain_target_id]))
        )
        await db.commit()


async def test_wp4_a05_submit_existing_checks_project_and_candidate_scope() -> None:
    svc = ApprovalService()
    suffix = _sfx()
    async with open_bypass_session() as db:
        dev = await _project_row(db)
        qa = await _project_row(db, QA_CODE)
        owner = await _new_user(db, prefix=f"wp4a05_{suffix}")
        candidate = CaseCandidate(
            project_id=int(qa.id),
            raw_question="cross project candidate",
            draft={"case_type": "SINGLE", "name": "cross", "query": "q"},
            status="NEW",
        )
        db.add(candidate)
        await db.commit()
        candidate_id = int(candidate.id)
        pat_dev = CurrentUser(
            id=int(owner.id),
            username=owner.username,
            display_name=owner.display_name,
            roles=frozenset(),
            permissions=frozenset(),
            platform_permissions=frozenset(),
            is_admin=False,
            project_id=int(dev.id),
            token_scopes=frozenset(ALL_PERMISSION_CODES),
            is_pat=True,
            token_scope_type="PROJECT",
        )
        pat_qa = CurrentUser(
            id=int(owner.id),
            username=owner.username,
            display_name=owner.display_name,
            roles=frozenset(),
            permissions=frozenset(),
            platform_permissions=frozenset(),
            is_admin=False,
            project_id=int(qa.id),
            token_scopes=frozenset(ALL_PERMISSION_CODES),
            is_pat=True,
            token_scope_type="PROJECT",
        )
        try:
            with pytest.raises(ForbiddenError):
                await svc.submit(
                    kind="CASE_PROMOTION",
                    payload={"case_ids": [1]},
                    user=pat_qa,
                    project=ProjectInfo(
                        id=int(dev.id),
                        code=dev.code,
                        stage=dev.stage,
                        domain_id=int(dev.domain_id),
                    ),
                )
            with pytest.raises(ForbiddenError):
                await svc.submit(
                    kind="CASE_TRANSFER",
                    payload={"candidate_id": candidate_id},
                    user=pat_dev,
                    project=ProjectInfo(
                        id=int(dev.id),
                        code=dev.code,
                        stage=dev.stage,
                        domain_id=int(dev.domain_id),
                    ),
                )
            await db.refresh(candidate)
            assert candidate.status == "NEW"
            pending = await db.scalar(
                select(ApprovalRequest.id).where(
                    ApprovalRequest.resource_id == candidate_id,
                    ApprovalRequest.kind.in_(["CASE_TRANSFER", "CASE_PROMOTION"]),
                )
            )
            assert pending is None
        finally:
            await db.execute(
                delete(ApprovalRequest).where(
                    ApprovalRequest.requested_by_id == int(owner.id)
                )
            )
            await db.execute(
                delete(CaseCandidate).where(CaseCandidate.id == candidate_id)
            )
            await db.execute(delete(SysUser).where(SysUser.id == owner.id))
            await db.commit()


async def test_wp4_a01_domain_and_project_member_mutations_recheck_after_lock(
    monkeypatch,
) -> None:
    from agent_eval.services.workspaces import onboarding as onboarding_service

    suffix = _sfx()
    async with open_bypass_session() as db:
        dev = await _project_row(db)
        admin = await _admin_user(db)
        dev_id = int(dev.id)
        domain_id = int(dev.domain_id)
        viewer_role = await _role_id(db, "DOMAIN_VIEWER")
        project_viewer = await _role_id(db, "PROJECT_VIEWER")
        admin_role = await _role_id(db, "SYSTEM_ADMIN")
        target_disable = await _new_user(db, prefix=f"wp4a01dis_{suffix}")
        target_admin = await _new_user(db, prefix=f"wp4a01adm_{suffix}")
        target_project = await _new_user(db, prefix=f"wp4a01prj_{suffix}")
        member = ProjectMember(
            project_id=dev_id, user_id=int(target_project.id), role_id=project_viewer
        )
        db.add(member)
        await db.commit()
        disable_id = int(target_disable.id)
        admin_target_id = int(target_admin.id)
        project_target_id = int(target_project.id)
        member_id = int(member.id)
        created_user_ids = [disable_id, admin_target_id, project_target_id]

        orig_user_lock = onboarding_service.lock_user_rows_for_update

        async def _hook_disable(session, *args, **kwargs):
            await orig_user_lock(session, *args, **kwargs)
            await session.execute(
                update(SysUser)
                .where(SysUser.id == disable_id)
                .values(status="DISABLED")
            )
            await session.flush()

        monkeypatch.setattr(
            onboarding_service, "lock_user_rows_for_update", _hook_disable
        )
        try:
            with pytest.raises(NotFoundError):
                await onboarding_service.upsert_domain_member(
                    db,
                    domain_id=domain_id,
                    user_id=disable_id,
                    role_id=viewer_role,
                    actor=admin,
                )
        finally:
            await db.rollback()
        assert (
            await db.scalar(
                select(DomainMember.id).where(
                    DomainMember.user_id == disable_id,
                    DomainMember.domain_id == domain_id,
                )
            )
            is None
        )

        async def _hook_admin(session, *args, **kwargs):
            await session.execute(
                sys_user_role.insert().values(
                    user_id=admin_target_id, role_id=admin_role
                )
            )
            await session.flush()
            await orig_user_lock(session, *args, **kwargs)

        monkeypatch.setattr(
            onboarding_service, "lock_user_rows_for_update", _hook_admin
        )
        try:
            with pytest.raises(ForbiddenError):
                await onboarding_service.upsert_domain_member(
                    db,
                    domain_id=domain_id,
                    user_id=admin_target_id,
                    role_id=viewer_role,
                    actor=admin,
                )
        finally:
            await db.rollback()
        await db.execute(
            delete(sys_user_role).where(sys_user_role.c.user_id == admin_target_id)
        )
        await db.commit()

        domain_member = DomainMember(
            domain_id=domain_id, user_id=admin_target_id, role_id=viewer_role
        )
        db.add(domain_member)
        await db.commit()
        domain_member_id = int(domain_member.id)

        async def _hook_admin_remove(session, *args, **kwargs):
            await session.execute(
                sys_user_role.insert().values(
                    user_id=admin_target_id, role_id=admin_role
                )
            )
            await session.flush()
            await orig_user_lock(session, *args, **kwargs)

        monkeypatch.setattr(
            onboarding_service, "lock_user_rows_for_update", _hook_admin_remove
        )
        try:
            with pytest.raises(ForbiddenError):
                await onboarding_service.remove_domain_member(
                    db, domain_id=domain_id, user_id=admin_target_id, actor=admin
                )
        finally:
            await db.rollback()
        assert await db.get(DomainMember, domain_member_id) is not None
        await db.execute(delete(DomainMember).where(DomainMember.id == domain_member_id))
        await db.execute(
            delete(sys_user_role).where(sys_user_role.c.user_id == admin_target_id)
        )
        await db.commit()

        orig_project_lock = workspaces_api.lock_project_row_for_update

        async def _hook_disable_domain(session, project_id, **kwargs):
            await session.execute(
                update(AgentDomain)
                .where(AgentDomain.id == domain_id)
                .values(is_active=False)
            )
            await session.flush()
            await orig_project_lock(session, project_id, **kwargs)

        monkeypatch.setattr(
            workspaces_api, "lock_project_row_for_update", _hook_disable_domain
        )
        try:
            with pytest.raises(NotFoundError):
                await workspaces_api.add_member(
                    dev_id,
                    workspaces_api.MemberCreate(
                        user_id=project_target_id, role_code="PROJECT_RUNNER"
                    ),
                    db=db,
                    user=admin,
                )
        finally:
            await db.rollback()
        assert (
            await db.scalar(
                select(ProjectMember.id).where(
                    ProjectMember.project_id == dev_id,
                    ProjectMember.user_id == project_target_id,
                )
            )
            == member_id
        )

        async def _hook_disable_project(session, project_id, **kwargs):
            await session.execute(
                update(Project).where(Project.id == dev_id).values(is_active=False)
            )
            await session.flush()
            await orig_project_lock(session, project_id, **kwargs)

        monkeypatch.setattr(
            workspaces_api, "lock_project_row_for_update", _hook_disable_project
        )
        try:
            with pytest.raises(NotFoundError):
                await workspaces_api.update_member(
                    dev_id,
                    member_id,
                    SimpleNamespace(role_code="PROJECT_RUNNER", role_id=None),
                    db=db,
                    user=admin,
                )
        finally:
            await db.rollback()
        assert await db.scalar(
            select(ProjectMember.role_id).where(ProjectMember.id == member_id)
        ) == project_viewer
        monkeypatch.setattr(
            workspaces_api, "lock_project_row_for_update", orig_project_lock
        )
        monkeypatch.setattr(
            onboarding_service, "lock_user_rows_for_update", orig_user_lock
        )
        await db.execute(
            delete(ProjectMember).where(ProjectMember.id == member_id)
        )
        await db.execute(delete(SysUser).where(SysUser.id.in_(created_user_ids)))
        await db.commit()


async def test_wp4_a07_domain_member_role_covers_uses_derived_snapshot() -> None:
    from agent_eval.services.approvals.handlers.access import _member_role_covers

    async with open_bypass_session() as db:
        viewer_id = await _role_id(db, "DOMAIN_VIEWER")
        dev_lead_id = await _role_id(db, "DOMAIN_DEV_LEAD")
        viewer = await db.get(SysRole, viewer_id)
        dev_lead = await db.get(SysRole, dev_lead_id)
        assert viewer is not None and dev_lead is not None
        assert await _member_role_covers(db, viewer_id, dev_lead) is False
        assert await _member_role_covers(db, dev_lead_id, viewer) is True


async def test_wp4_b07_l2_asset_write_invalidates_project_and_domain_epochs(
    client,
) -> None:
    from agent_eval.core.cache import read_cache

    suffix = _sfx()
    async with open_bypass_session() as db:
        dev = await _project_row(db)
        dev_id = int(dev.id)
        domain_id = int(dev.domain_id)
    before_project = await read_cache.get_epoch("l2_p", dev_id)
    before_domain = await read_cache.get_epoch("l2_d", domain_id)
    before_platform = await read_cache.get_epoch("l2", "platform")
    code = f"WP4-B07-MODEL-{suffix}"
    resp = await client.post(
        "/models",
        headers={"X-Project-Id": str(dev_id)},
        json={
            "code": code,
            "name": "wp4 l2 model",
            "role": "JUDGE",
            "connection_type": "OPENAI_COMPATIBLE",
            "provider": "openai-compatible",
            "base_url": "https://api.example.com/v1",
            "model_name": "mock-judge",
            "api_key": "sk-wp4",
            "is_active": True,
            "scope": "STAGE",
        },
    )
    assert resp.status_code == 200, resp.text
    model_id = int(resp.json()["id"])
    try:
        assert await read_cache.get_epoch("l2_p", dev_id) > before_project
        assert await read_cache.get_epoch("l2_d", domain_id) > before_domain
        assert await read_cache.get_epoch("l2", "platform") > before_platform
    finally:
        async with open_bypass_session() as db:
            await db.execute(delete(ModelConfig).where(ModelConfig.id == model_id))
            await db.commit()


async def test_wp4_b01_candidate_promote_cannot_bypass_freeze_with_pending(
    client,
) -> None:
    suffix = _sfx()
    async with open_bypass_session() as db:
        dev = await _project_row(db)
        dev_id = int(dev.id)
        role = await _new_role(
            db,
            code=f"WP4_B01_ROLE_{suffix}",
            scope="PROJECT",
            perms=("candidate:read", "candidate:promote"),
        )
        user = await _new_user(
            db, prefix=f"wp4b01_{suffix}", password="FreezePass123!"
        )
        username = user.username
        db.add(
            ProjectMember(
                project_id=dev_id, user_id=int(user.id), role_id=int(role.id)
            )
        )
        await db.commit()
        user_id = int(user.id)
        role_id = int(role.id)
    headers = {"X-Project-Id": str(dev_id)}
    cand_resp = await client.post(
        "/candidates",
        headers=headers,
        json={
            "raw_question": "伪造冻结版本",
            "draft": {
                "case_type": "SINGLE",
                "query": "q",
                "name": "wp4 freeze bypass",
            },
        },
    )
    assert cand_resp.status_code == 200, cand_resp.text
    cand_id = int(cand_resp.json()["id"])
    login = await client.post(
        "/auth/login",
        json={"username": username, "password": "FreezePass123!"},
    )
    assert login.status_code == 200, login.text
    token = login.json()["access_token"]
    try:
        resp = await client.post(
            f"/candidates/{cand_id}/promote",
            headers={
                "Authorization": f"Bearer {token}",
                "X-Project-Id": str(dev_id),
            },
            json={
                "name": "wp4 freeze bypass",
                "case": {"dataset_version": "v9", "review_status": "PENDING"},
            },
        )
        assert resp.status_code == 403, resp.text
        async with open_bypass_session() as db:
            candidate = await db.get(CaseCandidate, cand_id)
            assert candidate is not None and candidate.status == "NEW"
    finally:
        async with open_bypass_session() as db:
            await db.execute(delete(CaseCandidate).where(CaseCandidate.id == cand_id))
            await db.execute(
                delete(ProjectMember).where(ProjectMember.user_id == user_id)
            )
            await db.execute(
                delete(sys_role_permission).where(
                    sys_role_permission.c.role_id == role_id
                )
            )
            await db.execute(delete(SysRole).where(SysRole.id == role_id))
            await db.execute(delete(SysUser).where(SysUser.id == user_id))
            await db.commit()


async def test_wp4_b02_pull_and_sync_high_risk_normalize_pending_review() -> None:
    suffix = _sfx()
    async with open_bypass_session() as db:
        dev = await _project_row(db)
        qa = await _project_row(db, QA_CODE)
        admin = await _admin_user(db)
        lineage = uuid.uuid4().hex
        qa_case = await _new_case(
            db,
            project_id=int(qa.id),
            code=f"WP4-B02-QA-{suffix}",
            risk_level="HIGH",
            review_status="PENDING",
            dataset_version=None,
            lineage_key=lineage,
            case_tier="QA_BASELINE",
        )
        dev_case = await _new_case(
            db,
            project_id=int(dev.id),
            code=f"WP4-B02-DEV-{suffix}",
            risk_level="LOW",
            review_status="NOT_REQUIRED",
            dataset_version="v1",
            lineage_key=lineage,
            case_tier="DEV_WORKING",
        )
        await db.commit()
        qa_case_id = int(qa_case.id)
        dev_case_id = int(dev_case.id)
        dev_id = int(dev.id)
        try:
            pulled = await case_flow_service.pull_subset_from_qa(
                dev_id,
                [qa_case_id],
                operator=admin,
                conflict_policy="overwrite",
            )
            assert pulled.updated == 1
            await db.refresh(dev_case)
            assert dev_case.risk_level == "HIGH"
            assert dev_case.review_status == "PENDING"
            assert dev_case.reviewed_by is None
            assert dev_case.dataset_version is None
            latest_rev = await db.scalar(
                select(TestCaseRevision)
                .where(TestCaseRevision.case_id == dev_case_id)
                .order_by(TestCaseRevision.version.desc())
                .limit(1)
            )
            assert latest_rev is not None and "风险等级 HIGH" in (latest_rev.summary or "")

            dev_case.risk_level = "LOW"
            dev_case.review_status = "NOT_REQUIRED"
            dev_case.dataset_version = "v1"
            dev_case.reviewed_by = "legacy"
            await db.commit()
            synced = await case_flow_service.sync_from_upstream(
                dev_case_id, operator=admin
            )
            assert synced["version"] == 3
            await db.refresh(dev_case)
            assert dev_case.risk_level == "HIGH"
            assert dev_case.review_status == "PENDING"
            assert dev_case.reviewed_by is None
            assert dev_case.dataset_version is None
        finally:
            await db.execute(
                delete(TestCaseRevision).where(
                    TestCaseRevision.case_id.in_([qa_case_id, dev_case_id])
                )
            )
            await db.execute(
                delete(TestCase).where(TestCase.id.in_([qa_case_id, dev_case_id]))
            )
            await db.commit()
