"""ARCH-001 审计修复回归（FIX-04 · case_flow）：QA_GOLDEN 盲测隔离与 5 重防呆 / 鉴权加固。

覆盖 P0-06：``upstream-updates`` / ``upstream-diff`` / ``ignore-upstream`` 对无 QA 读权的纯 DEV
调用方严格过滤 / 拒绝黄金用例；``promotions/{id}`` 对无读权者屏蔽 ``target_snapshot`` / Diff
并仅返回变更布尔态，对有读权者返回 ``target_case_tier``；撤回改用项目权限校验；流转单查询
需 ``case:read``；证据 Trace 的请求 / 响应报文脱敏；``_apply_snapshot`` UPDATE 合并保留本地字段。
"""

from __future__ import annotations

import uuid
from datetime import datetime

import httpx
import pytest
from sqlalchemy import delete, select
from test_rbac_and_onboarding import (
    _add_pass,
    _bump_case,
    _current_user,
    _login,
    _make_user,
    _mk_case,
    _project,
)

from agent_eval.core.config import settings
from agent_eval.core.context import CurrentUser
from agent_eval.core.exceptions import ForbiddenError
from agent_eval.core.permissions import ALL_PERMISSION_CODES
from agent_eval.db.session import open_bypass_session
from agent_eval.main import app
from agent_eval.models.approval import ApprovalRequest as CasePromotion
from agent_eval.models.environment import Environment
from agent_eval.models.execution import ExecutionRecord, TurnTrace
from agent_eval.models.test_case import TestCase as CaseModel
from agent_eval.models.test_case import TestCaseRevision as RevisionModel
from agent_eval.models.user import SysAuditLog, SysPermission, SysRole, SysUser, sys_role_permission
from agent_eval.models.workspace import DomainMember, Project, ProjectMember
from agent_eval.services.case_flow import service as cf

pytestmark = [pytest.mark.asyncio, pytest.mark.postgres_rls]


async def _admin_current_user() -> CurrentUser:
    async with open_bypass_session() as db:
        user_id = (await db.execute(select(SysUser.id).where(SysUser.username == settings.admin_username))).scalar_one()
    return CurrentUser(
        id=int(user_id),
        username=settings.admin_username,
        display_name="admin",
        roles=frozenset({"SYSTEM_ADMIN"}),
        permissions=frozenset(ALL_PERMISSION_CODES),
        platform_permissions=frozenset(ALL_PERMISSION_CODES),
        is_admin=True,
    )


async def test_fix04_qa_golden_blind_test_and_promotion_detail_masking() -> None:
    sfx = uuid.uuid4().hex[:6]
    async with open_bypass_session() as db:
        bill_dev = await _project(db, "ask-bill-dev")
        bill_qa = await _project(db, "ask-bill-qa")
        await _make_user(db, f"f4_devlead_{sfx}", domain_memberships=(("ask-bill", "DOMAIN_DEV_LEAD"),))
        await _make_user(db, f"f4_qalead_{sfx}", domain_memberships=(("ask-bill", "DOMAIN_QA_LEAD"),))
        await _make_user(db, f"f4_runner_{sfx}", project_memberships=(("ask-bill-dev", "PROJECT_RUNNER"),))
        # 自定义项目角色：无任何 case:read / case_flow:* 权限
        nocase_role = SysRole(code=f"NO_CASE_READ_{sfx.upper()}", name="无用例读权", is_system=False, status="ACTIVE", scope="PROJECT")
        db.add(nocase_role)
        await db.flush()
        for code in ("project:read", "dashboard:read"):
            await db.execute(sys_role_permission.insert().values(role_id=nocase_role.id, permission_id=(await db.execute(select(SysPermission).where(SysPermission.code == code))).scalar_one().id))
        await _make_user(db, f"f4_nocase_{sfx}", project_memberships=((("ask-bill-dev", f"NO_CASE_READ_{sfx.upper()}")),))
        ids = {
            key: (await db.execute(select(SysUser.id).where(SysUser.username == f"f4_{key}_{sfx}"))).scalar_one()
            for key in ("devlead", "qalead", "runner", "nocase")
        }
        dev_env = Environment(code=f"F4-DEV-{sfx}", name="DEV 个人环境", base_url="http://127.0.0.1:8002", visibility="PERSONAL", owner_user_id=ids["runner"], project_id=bill_dev.id)
        qa_env = Environment(code=f"F4-QA-{sfx}", name="QA 共享环境", base_url="http://127.0.0.1:8002", visibility="SHARED", project_id=bill_qa.id)
        db.add_all([dev_env, qa_env])
        await db.commit()
        dev_env_id, qa_env_id = dev_env.id, qa_env.id
        nocase_role_id = nocase_role.id
    devlead = await _current_user(ids["devlead"])
    qalead = await _current_user(ids["qalead"])
    runner = await _current_user(ids["runner"])
    lineage = uuid.uuid4().hex
    case_ids: set[int] = set()
    transport = httpx.ASGITransport(app=app)
    try:
        dev_case = await _mk_case(bill_dev.id, f"F4-{sfx}", lineage=lineage, env_id=dev_env_id)
        case_ids.add(dev_case)
        await _add_pass(bill_dev.id, dev_case)
        created = await cf.submit_promotion(bill_dev.id, [dev_case], operator=devlead)
        approved = await cf.approve_promotion(created[0].id, project_id=bill_qa.id, reviewer=qalead)
        qa_case = int(approved.target_case_id)
        case_ids.add(qa_case)
        async with open_bypass_session() as db:
            qa_row = await db.get(CaseModel, qa_case)
            qa_row.case_tier = "QA_GOLDEN"
            qa_row.environment_id = qa_env_id
            dev_row = await db.get(CaseModel, dev_case)
            dev_row.upstream_case_id = qa_case
            dev_row.upstream_revision_version = 1
            await db.commit()
        await _bump_case(qa_case, expected_answer="账单总额为 100.00 元（黄金更新）")
        # 1. upstream-updates：纯 DEV 看不到 QA_GOLDEN 上游；具备 QA 读权的开发主管可见
        runner_updates = await cf.check_upstream_updates(bill_dev.id, operator=runner)
        assert all(item.upstream_case_id != qa_case for item in runner_updates)
        lead_updates = await cf.check_upstream_updates(bill_dev.id, operator=devlead)
        assert any(item.upstream_case_id == qa_case for item in lead_updates)
        # 2. upstream-diff / ignore-upstream / sync：黄金上游对纯 DEV 一律 403，不得泄露答案
        for call in (
            lambda: cf.get_upstream_diff(dev_case, operator=runner),
            lambda: cf.ignore_upstream_version(dev_case, operator=runner),
            lambda: cf.sync_from_upstream(dev_case, operator=runner),
        ):
            with pytest.raises(ForbiddenError):
                await call()
        diff = await cf.get_upstream_diff(dev_case, operator=devlead)
        assert diff.upstream_case_id == qa_case and diff.total >= 1
        # 3. 纯 DEV 提单：门禁报告中的黄金目标快照 / Diff 被屏蔽（仅变更布尔态）
        pending_by_runner = await cf.submit_promotion(bill_dev.id, [dev_case], operator=runner)
        assert pending_by_runner[0].status == "PENDING", pending_by_runner[0].gate_report
        lineage_gate = next(g for g in pending_by_runner[0].gate_report["gates"] if g["key"] == "LINEAGE_DEDUPE")
        assert "diff" not in lineage_gate["details"] and "semantic_diff" not in lineage_gate["details"]
        assert lineage_gate["details"]["target_snapshot_redacted"] is True
        assert lineage_gate["details"]["has_diff"] is True and lineage_gate["details"]["has_semantic_diff"] is True
        # 4. promotions/{id}：纯 DEV 仅得变更布尔态；具备 QA 读权者得到 target_case_tier=QA_GOLDEN
        masked = await cf.get_promotion_detail(pending_by_runner[0].id, project_id=bill_dev.id, operator=runner)
        assert masked.target_snapshot is None and masked.diff == [] and masked.semantic_diff == []
        assert masked.target_snapshot_redacted is True and masked.target_case_tier is None
        assert masked.has_diff is True and masked.has_semantic_diff is True
        visible = await cf.get_promotion_detail(pending_by_runner[0].id, project_id=bill_dev.id, operator=devlead)
        assert visible.target_case_tier == "QA_GOLDEN" and visible.target_snapshot is not None
        assert visible.target_snapshot_redacted is False and len(visible.diff) >= 1
        # 5. 撤回：发起方维护者（case_flow:promote_approve，非硬编码角色名）可撤回；非提交人且无维护权 403
        nocase = await _current_user(ids["nocase"])
        with pytest.raises(ForbiddenError):
            await cf.withdraw_promotion(pending_by_runner[0].id, project_id=bill_dev.id, operator=nocase)
        withdrawn = await cf.withdraw_promotion(pending_by_runner[0].id, project_id=bill_dev.id, operator=devlead)
        assert withdrawn.status == "WITHDRAWN"
        # 6. HTTP 层：promotions 列表 / 详情 / evidence-trace 需 case:read（或 case_flow:*）
        async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as client:
            _, nocase = await _login(client, f"f4_nocase_{sfx}")
            nocase = {**nocase, "X-Project-Id": str(bill_dev.id)}
            assert (await client.get("/approvals", headers=nocase, params={"category": "CASE", "box": "outgoing"})).status_code == 200
            assert (await client.get(f"/approvals/{pending_by_runner[0].id}", headers=nocase)).status_code == 403
            assert (await client.get(f"/approvals/{pending_by_runner[0].id}/evidence-trace", headers=nocase)).status_code == 403
            _, runner_h = await _login(client, f"f4_runner_{sfx}")
            runner_h = {**runner_h, "X-Project-Id": str(bill_dev.id)}
            resp = await client.get("/approvals", headers=runner_h, params={"category": "CASE", "box": "outgoing"})
            assert resp.status_code == 200 and any(row["id"] == pending_by_runner[0].id for row in resp.json()["items"])
            resp = await client.get(f"/approvals/{pending_by_runner[0].id}", headers=runner_h)
            assert resp.status_code == 200
            detail_body = resp.json()
            assert detail_body["source_snapshot"]
            assert detail_body["target_snapshot_redacted"] is True
            resp = await client.get("/case-flow/upstream-updates", headers=runner_h)
            assert resp.status_code == 200 and all(row["upstream_case_id"] != qa_case for row in resp.json())
            assert (await client.get(f"/case-flow/cases/{dev_case}/upstream-diff", headers=runner_h)).status_code == 403
    finally:
        async with open_bypass_session() as db:
            await db.execute(
                delete(CasePromotion).where(
                    CasePromotion.detail_json["lineage_key"].as_string() == lineage
                )
            )
            await db.execute(delete(ExecutionRecord).where(ExecutionRecord.case_id.in_(list(case_ids))))
            await db.execute(delete(RevisionModel).where(RevisionModel.case_id.in_(list(case_ids))))
            await db.execute(delete(CaseModel).where(CaseModel.id.in_(list(case_ids))))
            await db.execute(delete(Environment).where(Environment.code.in_([f"F4-DEV-{sfx}", f"F4-QA-{sfx}"])))
            await db.execute(delete(ProjectMember).where(ProjectMember.user_id.in_(ids.values())))
            await db.execute(delete(DomainMember).where(DomainMember.user_id.in_(ids.values())))
            await db.execute(delete(sys_role_permission).where(sys_role_permission.c.role_id == nocase_role_id))
            await db.execute(delete(SysRole).where(SysRole.id == nocase_role_id))
            await db.execute(delete(SysAuditLog).where(SysAuditLog.actor_id.in_(ids.values())))
            await db.execute(delete(SysUser).where(SysUser.id.in_(ids.values())))
            await db.commit()


def test_fix04_apply_snapshot_preserves_local_fields_on_update() -> None:
    case = CaseModel(
        id=1,
        project_id=1,
        code="C",
        name="n",
        case_type="SINGLE",
        status="FROZEN",
        priority="P1",
        query="旧问题",
        expected_answer="旧答案",
        grading_mode="LEGACY",
        input_type="CLEAR",
        current_version=2,
        review_status="APPROVED",
        owner="alice",
        dataset_version="v3",
        environment_id=77,
        dedupe_hash="dh",
        snapshot_id="snap-1",
        lineage_key="L",
        case_tier="QA_GOLDEN",
        origin_type="MANUAL",
    )
    snapshot = {
        "query": "新问题",
        "expected_answer": "新答案",
        "status": "DRAFT",
        "review_status": "NOT_REQUIRED",
        "owner": "bob",
        "dataset_version": "v9",
        "environment_id": 99,
        "dedupe_hash": "new-hash",
        "snapshot_id": "snap-9",
        "case_tier": "QA_BASELINE",
    }
    cf._apply_snapshot(case, snapshot, include_code=False)
    assert case.query == "新问题" and case.expected_answer == "新答案"
    assert case.status == "FROZEN" and case.review_status == "APPROVED" and case.owner == "alice"
    assert case.dataset_version == "v3" and case.environment_id == 77
    assert case.dedupe_hash == "dh" and case.snapshot_id == "snap-1"
    # 首次 CREATE 语义（preserve_local=False）：本地层字段随快照写入
    cf._apply_snapshot(case, snapshot, include_code=False, preserve_local=False)
    assert case.status == "DRAFT" and case.owner == "bob" and case.environment_id == 99


def test_fix04_semantic_diff_includes_prompt_codes() -> None:
    before = {"query": "q", "simulator_template_id": 1, "simulator_template_code": "SIM_A", "judge_template_code": "JUDGE_A"}
    after = {"query": "q", "simulator_template_id": 2, "simulator_template_code": "SIM_A", "judge_template_code": "JUDGE_B"}
    changed = cf.semantic_diff_snapshots(before, after)
    assert [item["field"] for item in changed] == ["judge_template_code"]


async def test_fix04_evidence_trace_redacts_request_and_response_payloads() -> None:
    sfx = uuid.uuid4().hex[:8]
    async with open_bypass_session() as db:
        dev_id = (await _project(db, "ask-bill-dev")).id
        qa_id = (await _project(db, "ask-bill-qa")).id
        qa_domain_id = (await db.get(Project, qa_id)).domain_id  # type: ignore[arg-type]
        case = CaseModel(
            project_id=qa_id, code=f"F4-TR-{sfx}", name="trace", case_type="SINGLE", status="ACTIVE", priority="P1",
            query="q", expected_answer="a", grading_mode="LEGACY", input_type="CLEAR", current_version=1,
            created_by="f4", updated_by="f4", lineage_key=uuid.uuid4().hex, case_tier="QA_BASELINE", origin_type="MANUAL",
        )
        db.add(case)
        await db.flush()
        trace_uid = uuid.uuid4().hex
        record = ExecutionRecord(
            project_id=qa_id, trace_uid=trace_uid, task_id=None, case_id=case.id, case_version=1,
            case_snapshot={"code": case.code, "name": "trace"}, source="DEBUG", status="FAIL", pass_flag=False,
            total_score=1.0, attempt_no=1, started_at=datetime.now(), finished_at=datetime.now(), trace_blob_ref=f"p_{qa_id}/2026-01/t_x/exec_1.json.zst",
        )
        db.add(record)
        await db.flush()
        db.add(
            TurnTrace(
                project_id=qa_id, execution_id=record.id, turn_index=1, query="问题", final_answer="回答",
                request_payload={"headers": {"Authorization": "Bearer top-secret-token", "X-Trace": "on"}, "body": {"api_key": "sk-live-123", "q": "问题"}},
                response_raw={"data": {"password": "pw-123", "answer": "回答"}},
                trace_blob_ref=f"p_{qa_id}/2026-01/t_x/exec_1.json.zst",
            )
        )
        promotion = CasePromotion(
            kind="CASE_TRANSFER",
            category="CASE",
            status="PENDING",
            target_scope="PROJECT",
            source_domain_id=qa_domain_id,
            source_project_id=qa_id,
            target_project_id=dev_id,
            resource_type="test_case",
            resource_id=case.id,
            source_version=1,
            title="QA→DEV 附证据",
            summary="QA→DEV 附证据",
            requested_by_name="f4_qa",
            detail_json={
                "direction": "QA_TO_DEV",
                "action_type": "CREATE",
                "attached_trace_uid": trace_uid,
                "source_snapshot": {"code": case.code, "name": "trace"},
            },
        )
        db.add(promotion)
        await db.flush()
        promotion_id, execution_id, case_id = promotion.id, record.id, case.id
        await db.commit()
    try:
        operator = await _admin_current_user()
        evidence = await cf.get_promotion_evidence_trace(promotion_id, project_id=dev_id, operator=operator)
        turn = evidence.turns[0]
        assert turn["query"] == "问题" and turn["final_answer"] == "回答"
        assert turn["request"]["headers"]["Authorization"] == "***"
        assert turn["request"]["headers"]["X-Trace"] == "on"
        assert turn["request"]["body"]["api_key"] == "***" and turn["request"]["body"]["q"] == "问题"
        assert turn["response"]["data"]["password"] == "***" and turn["response"]["data"]["answer"] == "回答"
        text = str(evidence.model_dump())
        for secret in ("top-secret-token", "sk-live-123", "pw-123"):
            assert secret not in text, secret
    finally:
        async with open_bypass_session() as db:
            await db.execute(delete(CasePromotion).where(CasePromotion.id == promotion_id))
            await db.execute(delete(TurnTrace).where(TurnTrace.execution_id == execution_id))
            await db.execute(delete(ExecutionRecord).where(ExecutionRecord.id == execution_id))
            await db.execute(delete(CaseModel).where(CaseModel.id == case_id))
            await db.commit()
