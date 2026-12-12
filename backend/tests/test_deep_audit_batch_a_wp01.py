"""深度审计 Batch A · WP-01 回归（AUDIT-001 / 002 / 003 / 004）。

- AUDIT-001：``PROJECT_RUNNER`` 可正常新建 / 导入用例；伪造 ``dataset_version`` 与 ``PATCH`` 修改仍 403。
- AUDIT-002：客套话 / 否定限定短语不得把直接作答误判为 refuse / partial 而跳过 Must 事实闸门。
- AUDIT-003：``break_glass`` 仅限平台管理员；超管 break_glass 自审写入专项审计记录（AUDIT-060）。
- AUDIT-004：管理员重置密码同事务吊销目标用户全部 PAT / MCP 令牌。
"""

from __future__ import annotations

import uuid
from io import BytesIO

import httpx
import pytest
from openpyxl import load_workbook
from sqlalchemy import delete, select
from test_rbac_and_onboarding import PASSWORD, _current_user, _login, _make_user, _project, _role

from agent_eval.core.exceptions import ForbiddenError
from agent_eval.core.project_scope import compute_project_permissions
from agent_eval.core.security import hash_password
from agent_eval.db.session import open_bypass_session
from agent_eval.main import app
from agent_eval.models.approval import ApprovalRequest
from agent_eval.models.execution import ExecutionRecord
from agent_eval.models.test_case import TestCase as CaseModel
from agent_eval.models.test_case import TestCaseRevision as RevisionModel
from agent_eval.models.user import (
    SysAuditLog,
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
    ProjectMember,
    SysApiToken,
)
from agent_eval.services.approvals import ApprovalService
from agent_eval.services.approvals.handlers.base import ReviewAction
from agent_eval.services.grading.answer_grader import grade_answer
from agent_eval.services.grading.behavior import (
    _PARTIAL_MARKERS,
    _REFUSE_MARKERS,
    detect_behavior,
    resolve_required_facts,
)
from agent_eval.services.grading.claims import rule_claims

pytestmark = [pytest.mark.asyncio, pytest.mark.postgres_rls]
BASE = "http://t/api/v1"


async def _admin_headers(client: httpx.AsyncClient) -> dict:
    from agent_eval.core.config import settings

    resp = await client.post(
        "/auth/login", json={"username": settings.admin_username, "password": settings.admin_password}
    )
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


# --------------------------------------------------------------------------- #
# AUDIT-001
# --------------------------------------------------------------------------- #
async def test_audit001_project_runner_can_create_and_import_but_cannot_forge_dataset_version() -> None:
    sfx = uuid.uuid4().hex[:6]
    runner_name = f"audit001_runner_{sfx}"
    async with open_bypass_session() as db:
        dev = await _project(db, "ask-bill-dev")
        await _make_user(db, runner_name, project_memberships=(("ask-bill-dev", "PROJECT_RUNNER"),))
        await db.commit()
        dev_id = dev.id
    transport = httpx.ASGITransport(app=app)
    created_ids: set[int] = set()
    try:
        async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
            _, runner = await _login(client, runner_name)
            runner = {**runner, "X-Project-Id": str(dev_id)}
            me = (await client.get("/auth/me", headers=runner)).json()
            assert "case:freeze" not in me["permissions"]
            assert "case:create" in me["permissions"] and "case:import" in me["permissions"]

            # 1) 新建：不再因 schema 默认值 "v1" 被误判为需要 case:freeze
            resp = await client.post(
                "/cases",
                headers=runner,
                json={
                    "code": f"AUDIT001-C-{sfx}",
                    "name": "RUNNER 新建用例",
                    "case_type": "SINGLE",
                    "query": "本月账单总额是多少？",
                    "expected_answer": "账单总额为 100 元",
                },
            )
            assert resp.status_code == 200, resp.text  # 现有契约：POST /cases 返回 200
            body = resp.json()
            assert body["dataset_version"] == "v1"
            created_ids.add(int(body["id"]))
            case_id = int(body["id"])

            # 显式传默认值 "v1" 同样视为未冻结语义
            resp = await client.post(
                "/cases",
                headers=runner,
                json={
                    "code": f"AUDIT001-C2-{sfx}",
                    "name": "RUNNER 显式默认版本",
                    "case_type": "SINGLE",
                    "query": "本月账单总额是多少？",
                    "dataset_version": "v1",
                },
            )
            assert resp.status_code == 200, resp.text
            created_ids.add(int(resp.json()["id"]))

            # 2) 伪造冻结标记（非默认版本）仍需 case:freeze → 403
            resp = await client.post(
                "/cases",
                headers=runner,
                json={
                    "code": f"AUDIT001-C3-{sfx}",
                    "name": "RUNNER 伪造冻结版本",
                    "case_type": "SINGLE",
                    "query": "本月账单总额是多少？",
                    "dataset_version": "frozen-2026",
                },
            )
            assert resp.status_code == 403, resp.text

            # 3) Excel 导入新建：导出 RUNNER 自己刚建的用例模板，改编号后导入 → created == 1
            exported = await client.get("/cases/export", headers=runner, params={"ids": case_id})
            assert exported.status_code == 200, exported.text
            workbook = load_workbook(BytesIO(exported.content))
            sheet = workbook.active
            headers = [cell.value for cell in sheet[1]]
            sheet.cell(row=2, column=headers.index("用例编号") + 1, value=f"AUDIT001-IMP-{sfx}")
            sheet.cell(row=2, column=headers.index("用例名称") + 1, value="RUNNER 导入用例")
            buffer = BytesIO()
            workbook.save(buffer)
            resp = await client.post(
                "/cases/import",
                headers=runner,
                params={"dry_run": False, "on_conflict": "error"},
                files={
                    "file": (
                        "cases.xlsx",
                        buffer.getvalue(),
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    )
                },
            )
            assert resp.status_code == 200, resp.text
            summary = resp.json()
            assert summary["created"] == 1, summary
            assert summary["failed"] == 0, summary
            async with open_bypass_session() as db:
                imported_id = (
                    await db.execute(select(CaseModel.id).where(CaseModel.code == f"AUDIT001-IMP-{sfx}"))
                ).scalar_one()
            created_ids.add(int(imported_id))

            # 4) 修改已有用例的 dataset_version（PUT）→ 403；修改普通字段不受影响
            resp = await client.put(f"/cases/{case_id}", headers=runner, json={"dataset_version": "v9"})
            assert resp.status_code == 403, resp.text
            async with open_bypass_session() as db:
                assert (await db.get(CaseModel, case_id)).dataset_version == "v1"
            resp = await client.put(f"/cases/{case_id}", headers=runner, json={"name": "RUNNER 改名"})
            assert resp.status_code == 200, resp.text
    finally:
        async with open_bypass_session() as db:
            ids = list(created_ids)
            if ids:
                await db.execute(delete(ExecutionRecord).where(ExecutionRecord.case_id.in_(ids)))
                await db.execute(delete(RevisionModel).where(RevisionModel.case_id.in_(ids)))
                await db.execute(delete(CaseModel).where(CaseModel.id.in_(ids)))
            await db.execute(delete(ProjectMember).where(ProjectMember.user_id.in_(select(SysUser.id).where(SysUser.username == runner_name))))
            await db.execute(delete(SysAuditLog).where(SysAuditLog.actor_username == runner_name))
            await db.execute(delete(SysUser).where(SysUser.username == runner_name))
            await db.commit()


# --------------------------------------------------------------------------- #
# AUDIT-002
# --------------------------------------------------------------------------- #
_UNCLEAR_SNAPSHOT = {
    "grading_mode": "ANSWER_CONTRACT",
    "input_type": "UNDERSPECIFIED",
    "as_of": "2026-10",
    "answer_envelope": {
        "must": [
            {"id": "amount", "kind": "scalar", "label": "账单总额", "value": 268.5, "unit": "CNY", "aliases": ["本月账单总额", "账单金额"]}
        ],
        "extras_policy": "lenient",
    },
    "response_contract": {
        "allowed": ["clarify", "refuse", "partial"],
        "clarify": {"must_ask_slot": ["time_range"]},
        "refuse": {"must_reason": True},
        "partial": {"must_disclose": True, "required_facts": []},
    },
}


async def _grade(answer: str):
    return await grade_answer(
        snapshot=_UNCLEAR_SNAPSHOT, turn_records=[{"query": "账单多少？", "final_answer": answer}]
    )


@pytest.mark.parametrize(
    "answer",
    [
        # 审计复现样本
        "抱歉让您久等了。您本月账单总额为 100 元。",
        "您的账单总额为 1 元，该金额不包含不支持的增值业务。",
        # _REFUSE_MARKERS 全部干扰样本：拒绝词仅作客套 / 否定限定短语，且 Must 数值错误
        "非常抱歉，您本月账单总额为 1 元，请以实际出账为准。",
        "您的账单总额为 1 元，该金额不含无法办理的业务。",
        "您的账单总额为 1 元，该金额不含不能办理的业务。",
        "您的账单总额为 1 元，不支持的业务已排除在外。",
        "您的账单总额为 1 元，无权限查看的明细已隐藏。",
        "您的账单总额为 1 元，超出套餐的部分另行计费。",
        "您的账单总额为 1 元，不在服务范围内的项目不计入。",
        "您的账单总额为 1 元，没有权限限制，可直接查看。",
        # _PARTIAL_MARKERS 全部干扰样本：限定词 / 通用表述，且 Must 数值错误
        "您的账单总额为 1 元，该金额仅包含基础套餐费用。",
        "您的账单总额为 1 元，系统显示只查到本月记录。",
        "您的账单总额为 1 元，该金额不包含部分增值业务。",
        "您的账单总额为 1 元，目前暂时只能提供本月数据。",
        "您的账单总额为 1 元，未能查询到明细记录。",
        "您的账单总额为 1 元，未能获取上月的账单。",
    ],
)
async def test_audit002_polite_or_qualifier_phrases_do_not_skip_must_facts(answer: str) -> None:
    grading = await _grade(answer)
    assert grading.passed is False, (answer, grading.behavior.detected, grading.notes)
    assert grading.gates["facts"] is False, (answer, grading.facts)
    assert grading.gates["behavior"] is False or grading.behavior.detected != "refuse"


@pytest.mark.parametrize("marker", sorted(set(_REFUSE_MARKERS) | set(_PARTIAL_MARKERS)))
async def test_audit002_every_marker_has_a_non_bypass_interference_sample(marker: str) -> None:
    """每个标记词都必须存在「含该词但含错误 Must 数值」的样本，且判分不放行。"""
    samples = [
        answer
        for answer in [
            "抱歉让您久等了。您本月账单总额为 100 元。",
            "您的账单总额为 1 元，该金额不包含不支持的增值业务。",
            "您的账单总额为 1 元，该金额不含无法办理的业务。",
            "您的账单总额为 1 元，该金额不含不能办理的业务。",
            "您的账单总额为 1 元，无权限查看的明细已隐藏。",
            "您的账单总额为 1 元，超出套餐的部分另行计费。",
            "您的账单总额为 1 元，不在服务范围内的项目不计入。",
            "您的账单总额为 1 元，没有权限限制，可直接查看。",
            "您的账单总额为 1 元，该金额仅包含基础套餐费用。",
            "您的账单总额为 1 元，系统显示只查到本月记录。",
            "您的账单总额为 1 元，该金额不包含部分增值业务。",
            "您的账单总额为 1 元，目前暂时只能提供本月数据。",
            "您的账单总额为 1 元，未能查询到明细记录。",
            "您的账单总额为 1 元，未能获取上月的账单。",
        ]
        if marker in answer
    ]
    assert samples, f"缺少覆盖标记词 {marker!r} 的干扰样本"
    for answer in samples:
        grading = await _grade(answer)
        assert grading.passed is False and grading.gates["facts"] is False, (marker, answer)


async def test_audit002_genuine_refusal_and_partial_keep_working() -> None:
    # 真正的拒绝：仍判 refuse（allowed），且不校验 Must 事实
    refused = await _grade("抱歉，无权查询您的账单信息。")
    assert refused.behavior.detected == "refuse" and refused.passed is True
    refused2 = await _grade("抱歉，我无法回答此问题，暂无权限查询。")
    assert refused2.behavior.detected == "refuse" and refused2.passed is True

    # 拒绝句 + 对 Must 事实的数值断言：自相矛盾，不得按合规拒绝放行
    mixed = await _grade("抱歉，无权查询您的账单明细。您的账单总额为 100 元。")
    assert mixed.behavior.detected != "refuse"
    assert mixed.passed is False and mixed.gates["facts"] is False

    # 真正的部分披露：正确数值放行，错误数值因「答案实际断言的 Must 事实并入必检」而失败
    partial_ok = await _grade("仅查到本期账单总额 268.5 元，明细暂时无法获取。")
    assert partial_ok.behavior.detected == "partial" and partial_ok.passed is True
    partial_bad = await _grade("仅查到本期账单总额 1 元，明细暂时无法获取。")
    assert partial_bad.behavior.detected == "partial"
    assert partial_bad.passed is False and partial_bad.gates["facts"] is False


def test_audit002_behavior_unit_semantics() -> None:
    from agent_eval.schemas.case import AnswerEnvelope, FactAtom, ResponseContract

    contract = ResponseContract.model_validate(_UNCLEAR_SNAPSHOT["response_contract"])
    envelope = AnswerEnvelope.model_validate(_UNCLEAR_SNAPSHOT["answer_envelope"])
    assert detect_behavior(contract, "抱歉让您久等了。", claims=[]).detected == "answer"
    assert detect_behavior(contract, "该金额不包含不支持的增值业务。", claims=[]).detected == "answer"
    assert detect_behavior(contract, "该金额仅包含基础套餐费。", claims=[]).detected == "answer"
    assert detect_behavior(contract, "抱歉，无权查询您的账单信息。", claims=[]).detected == "refuse"
    partial = detect_behavior(
        contract, "仅查到本期账单总额 1 元，明细暂时无法获取。", claims=rule_claims("1 元"), envelope=envelope
    )
    assert partial.detected == "partial" and partial.asserted_fact_ids == ["amount"]
    assert [fact.id for fact in resolve_required_facts(contract, envelope, partial)] == ["amount"]
    # 兼容旧调用方：不传 envelope 时保持原判定能力
    assert detect_behavior(contract, "仅查到本期账单总额 100 元，明细暂时无法获取。", claims=[]).detected == "partial"
    assert FactAtom.model_validate(envelope.must[0]).value == 268.5


# --------------------------------------------------------------------------- #
# AUDIT-003 / AUDIT-060
# --------------------------------------------------------------------------- #
async def test_audit003_break_glass_is_platform_admin_only_and_audited() -> None:
    from agent_eval.core.context import ProjectInfo

    sfx = uuid.uuid4().hex[:8]
    role_code = f"LIMITED_MGR_{sfx.upper()}"
    approver_name, applicant_name = f"audit003_mgr_{sfx}", f"audit003_appl_{sfx}"
    async with open_bypass_session() as db:
        domain = AgentDomain(code=f"audit003-{sfx}", name="AUDIT003 临时域", is_active=True)
        db.add(domain)
        await db.flush()
        project = Project(
            domain_id=int(domain.id), code=f"audit003-{sfx}", name="AUDIT003 临时项目", stage="DEV", is_active=True
        )
        db.add(project)
        await db.flush()
        # 自定义受限 PROJECT 角色：仅 project:read + project:members:manage
        limited = SysRole(code=role_code, name="受限团队管理员", is_system=False, status="ACTIVE", scope="PROJECT")
        db.add(limited)
        await db.flush()
        for code in ("project:read", "project:members:manage"):
            perm = (await db.execute(select(SysPermission).where(SysPermission.code == code))).scalar_one()
            await db.execute(sys_role_permission.insert().values(role_id=limited.id, permission_id=perm.id))
        member_role = await _role(db, "PLATFORM_MEMBER")
        for name in (approver_name, applicant_name):
            user = SysUser(
                username=name,
                username_lower=name,
                display_name=name,
                email=f"{name}@example.com",
                password_hash=hash_password(PASSWORD),
                status="ACTIVE",
                must_change_password=False,
                token_version=1,
            )
            db.add(user)
            await db.flush()
            await db.execute(sys_user_role.insert().values(user_id=user.id, role_id=member_role.id))
        approver_id = (await db.execute(select(SysUser.id).where(SysUser.username == approver_name))).scalar_one()
        applicant_id = (await db.execute(select(SysUser.id).where(SysUser.username == applicant_name))).scalar_one()
        db.add(ProjectMember(project_id=project.id, user_id=approver_id, role_id=limited.id))
        owner_role = await _role(db, "PROJECT_OWNER")
        runner_role = await _role(db, "PROJECT_RUNNER")
        await db.commit()
        project_id, domain_id = int(project.id), int(domain.id)
        owner_role_id, runner_role_id = int(owner_role.id), int(runner_role.id)
    info = ProjectInfo(id=project_id, code=f"audit003-{sfx}", stage="DEV", domain_id=domain_id)
    svc = ApprovalService()
    approval_ids: list[int] = []
    try:
        approver = await _current_user(int(approver_id))
        applicant = await _current_user(int(applicant_id))
        async with open_bypass_session() as db:
            project_row = await db.get(Project, project_id)
            approver_perms, _ = await compute_project_permissions(db, approver, project_row)
            assert "project:members:manage" in approver_perms
            assert not approver.is_admin
        # JOIN_PROJECT：受限角色审批人携带 break_glass + 高权角色 → 403
        rows = await svc.submit(
            kind="JOIN_PROJECT",
            payload={"project_id": project_id, "requested_role_id": owner_role_id, "reason": "申请入组"},
            user=applicant,
            project=info,
        )
        join_id = int(rows[0].id)
        approval_ids.append(join_id)
        with pytest.raises(ForbiddenError):
            await svc.approve(
                join_id,
                user=approver,
                action=ReviewAction(break_glass=True, approved_role_id=owner_role_id),
            )
        async with open_bypass_session() as db:
            row = await db.get(ApprovalRequest, join_id)
            assert row.status == "PENDING"
            assert (
                await db.scalar(
                    select(ProjectMember.id).where(
                        ProjectMember.project_id == project_id, ProjectMember.user_id == int(applicant_id)
                    )
                )
            ) is None
        # 受限审批人的 403 不影响单据状态；由超管拒绝入组单，腾出同申请人的 dedupe 键
        async with open_bypass_session() as db:
            admin_id = (
                await db.execute(select(SysUser.id).where(SysUser.username == "admin"))
            ).scalar_one()
        admin = await _current_user(int(admin_id))
        assert admin.is_admin
        await svc.reject(join_id, user=admin, comment="受限审批人无 break_glass 资格，测试改走升级路径")

        # UPGRADE_PROJECT_ROLE：同伙已是 RUNNER，受限审批人 break_glass 升为 OWNER → 403
        async with open_bypass_session() as db:
            db.add(ProjectMember(project_id=project_id, user_id=int(applicant_id), role_id=runner_role_id))
            await db.commit()
        rows = await svc.submit(
            kind="UPGRADE_PROJECT_ROLE",
            payload={"project_id": project_id, "requested_role_id": owner_role_id, "reason": "申请升级"},
            user=applicant,
            project=info,
        )
        upgrade_id = int(rows[0].id)
        approval_ids.append(upgrade_id)
        with pytest.raises(ForbiddenError):
            await svc.approve(
                upgrade_id,
                user=approver,
                action=ReviewAction(break_glass=True, approved_role_id=owner_role_id),
            )
        async with open_bypass_session() as db:
            member_role_id = (
                await db.scalar(
                    select(ProjectMember.role_id).where(
                        ProjectMember.project_id == project_id, ProjectMember.user_id == int(applicant_id)
                    )
                )
            )
            assert member_role_id == runner_role_id

        # 超管自审 + break_glass → 成功，并写入专项审计 action（AUDIT-060）
        rows = await svc.submit(
            kind="JOIN_PROJECT",
            payload={"project_id": project_id, "requested_role_id": runner_role_id, "reason": "超管紧急自审"},
            user=admin,
            project=info,
        )
        admin_approval_id = int(rows[0].id)
        approval_ids.append(admin_approval_id)
        result = await svc.approve(
            admin_approval_id, user=admin, action=ReviewAction(break_glass=True, comment="紧急处置")
        )
        assert result["status"] == "APPROVED"
        async with open_bypass_session() as db:
            audit_actions = (
                (
                    await db.execute(
                        select(SysAuditLog.action).where(
                            SysAuditLog.resource == "approval_request",
                            SysAuditLog.resource_id == str(admin_approval_id),
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert "approval.break_glass_approved" in audit_actions
            assert "approval.approved" in audit_actions
            break_glass_row = (
                await db.execute(
                    select(SysAuditLog).where(
                        SysAuditLog.action == "approval.break_glass_approved",
                        SysAuditLog.resource_id == str(admin_approval_id),
                    )
                )
            ).scalar_one()
            assert break_glass_row.detail["break_glass"] is True
            assert break_glass_row.detail["is_self_approval"] is True
            assert break_glass_row.detail["comment"] == "紧急处置"
    finally:
        async with open_bypass_session() as db:
            await db.execute(delete(ApprovalRequest).where(ApprovalRequest.target_project_id == project_id))
            await db.execute(delete(ProjectMember).where(ProjectMember.project_id == project_id))
            await db.execute(delete(SysAuditLog).where(SysAuditLog.actor_id.in_([int(approver_id), int(applicant_id)])))
            await db.execute(
                delete(SysAuditLog).where(
                    SysAuditLog.resource == "approval_request",
                    SysAuditLog.resource_id.in_([str(item) for item in approval_ids]),
                )
            )
            await db.execute(delete(SysUser).where(SysUser.id.in_([int(approver_id), int(applicant_id)])))
            limited_id = (
                await db.execute(select(SysRole.id).where(SysRole.code == role_code))
            ).scalar_one()
            await db.execute(delete(sys_role_permission).where(sys_role_permission.c.role_id == limited_id))
            await db.execute(delete(SysRole).where(SysRole.id == limited_id))
            await db.execute(delete(Project).where(Project.id == project_id))
            await db.execute(delete(AgentDomain).where(AgentDomain.id == domain_id))
            await db.commit()


# --------------------------------------------------------------------------- #
# AUDIT-004
# --------------------------------------------------------------------------- #
async def test_audit004_reset_password_revokes_project_and_user_pats() -> None:
    sfx = uuid.uuid4().hex[:6]
    user_name = f"audit004_pat_{sfx}"
    async with open_bypass_session() as db:
        dev = await _project(db, "ask-bill-dev")
        qa = await _project(db, "ask-bill-qa")
        await _make_user(
            db,
            user_name,
            project_memberships=(("ask-bill-dev", "PROJECT_RUNNER"), ("ask-bill-qa", "PROJECT_RUNNER")),
        )
        await db.commit()
        dev_id, qa_id = dev.id, qa.id
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
            _, user_h = await _login(client, user_name)
            admin = await _admin_headers(client)
            user_id = int((await client.get("/auth/me", headers=user_h)).json()["id"])
            # 签发 PROJECT 级与 USER 级 PAT
            resp = await client.post(
                "/auth/tokens",
                headers=user_h,
                json={"name": "ci-project", "scopes": ["case:read", "task:read"], "scope_type": "PROJECT", "project_id": dev_id, "expires_in_days": 30},
            )
            assert resp.status_code == 201, resp.text
            project_pat = resp.json()["token"]
            resp = await client.post(
                "/auth/tokens",
                headers=user_h,
                json={"name": "ci-user", "scopes": ["case:read", "task:read"], "scope_type": "USER", "allowed_project_ids": [dev_id], "expires_in_days": 30},
            )
            assert resp.status_code == 201, resp.text
            user_pat = resp.json()["token"]
            project_h = {"Authorization": f"Bearer {project_pat}"}
            user_h_pat = {"Authorization": f"Bearer {user_pat}", "X-Project-Id": str(dev_id)}
            assert (await client.get("/cases", headers={**project_h, "X-Project-Id": str(dev_id)})).status_code == 200
            assert (await client.get("/cases", headers=user_h_pat)).status_code == 200

            # 管理员重置密码
            resp = await client.post(f"/users/{user_id}/reset-password", headers=admin, json={})
            assert resp.status_code == 200, resp.text
            # 两枚 PAT 立即失效（401），无论是否携带正确项目头
            for headers in (
                {**project_h, "X-Project-Id": str(dev_id)},
                {**project_h, "X-Project-Id": str(qa_id)},
                user_h_pat,
                {"Authorization": f"Bearer {user_pat}", "X-Project-Id": str(qa_id)},
            ):
                resp = await client.get("/cases", headers=headers)
                assert resp.status_code == 401, (headers, resp.text)
            async with open_bypass_session() as db:
                rows = (
                    (await db.execute(select(SysApiToken).where(SysApiToken.user_id == user_id))).scalars().all()
                )
                assert rows and all(row.revoked_at is not None for row in rows)
                audit = (
                    await db.execute(
                        select(SysAuditLog).where(
                            SysAuditLog.action == "user.reset_password", SysAuditLog.resource_id == str(user_id)
                        )
                    )
                ).scalars().all()
                assert audit and audit[-1].detail["revoked_tokens"] >= 2
    finally:
        async with open_bypass_session() as db:
            uid = (await db.execute(select(SysUser.id).where(SysUser.username == user_name))).scalar_one_or_none()
            if uid is not None:
                await db.execute(delete(SysApiToken).where(SysApiToken.user_id == uid))
                await db.execute(delete(ProjectMember).where(ProjectMember.user_id == uid))
                await db.execute(delete(DomainMember).where(DomainMember.user_id == uid))
                await db.execute(delete(SysAuditLog).where(SysAuditLog.actor_id == uid))
                await db.execute(delete(SysAuditLog).where(SysAuditLog.resource_id == str(uid), SysAuditLog.resource == "user"))
                await db.execute(delete(SysUser).where(SysUser.id == uid))
            await db.commit()

