"""Domain 2 终审回归：Prompt 血缘发布 / 候选退回重提 / 事实评审清冻结 / batch_fields 无副作用 / rollback 作用域。"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from io import BytesIO
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from openpyxl import load_workbook
from sqlalchemy import delete, event, select
from sqlalchemy.dialects import postgresql

from agent_eval.api.v1.candidates import (
    promote_candidate,
    reject_candidate,
    update_candidate,
)
from agent_eval.api.v1.case_workbench import batch_fields
from agent_eval.api.v1.prompts import PROMPT_SPEC
from agent_eval.core.cache import read_cache
from agent_eval.core.config import settings
from agent_eval.core.context import CurrentUser, ProjectInfo, current_project_var, project_context
from agent_eval.core.exceptions import ConflictError
from agent_eval.core.permissions import ALL_PERMISSION_CODES
from agent_eval.core.security import hash_password
from agent_eval.db.session import engine, open_bypass_session
from agent_eval.main import app
from agent_eval.models.approval import ApprovalRequest
from agent_eval.models.candidate import CaseCandidate
from agent_eval.models.case_workbench import CaseFieldDefinition
from agent_eval.models.prompt_template import PromptTemplate, PromptTemplateVersion
from agent_eval.models.test_case import TestCase as CaseModel
from agent_eval.models.test_case import TestCaseRevision as RevisionModel
from agent_eval.models.user import SysAuditLog, SysRole, SysUser
from agent_eval.models.workspace import Project, ProjectMember
from agent_eval.schemas.case_workbench import BatchFieldsRequest
from agent_eval.schemas.ops import CandidatePromoteRequest, CandidateUpdate
from agent_eval.services.approvals import ApprovalService
from agent_eval.services.approvals.handlers.asset import AssetHandler
from agent_eval.services.asset_collaboration import publish_asset_to_domain
from agent_eval.services.case_flow import service as case_flow_service
from agent_eval.services.case_workbench import fields as field_service

pytestmark = pytest.mark.asyncio

BASE = "http://test/api/v1"
QA_CODE = "ask-bill-qa"
DEV_CODE = "ask-bill-dev"


def _suffix() -> str:
    return uuid.uuid4().hex[:8]


async def _project_info(code: str) -> ProjectInfo:
    async with open_bypass_session() as db:
        row = (
            await db.execute(
                select(Project.id, Project.code, Project.stage, Project.domain_id).where(
                    Project.code == code
                )
            )
        ).one_or_none()
    assert row is not None, f"项目 {code} 不存在"
    return ProjectInfo(
        id=int(row[0]),
        code=str(row[1]),
        stage=str(row[2]),
        domain_id=int(row[3]),
    )


async def _admin_user() -> CurrentUser:
    async with open_bypass_session() as db:
        row = (
            await db.execute(
                select(SysUser.id, SysUser.username).where(
                    SysUser.username == settings.admin_username
                )
            )
        ).one()
    return CurrentUser(
        id=int(row[0]),
        username=str(row[1]),
        display_name="管理员",
        roles=frozenset({"SYSTEM_ADMIN"}),
        permissions=frozenset(ALL_PERMISSION_CODES),
        is_admin=True,
    )


async def _make_member_user(
    username: str, project_id: int, role_code: str
) -> tuple[int, CurrentUser]:
    async with open_bypass_session() as db:
        role = (
            await db.execute(select(SysRole).where(SysRole.code == role_code))
        ).scalar_one()
        user = SysUser(
            username=username,
            username_lower=username.lower(),
            display_name=username,
            password_hash=hash_password("Wp02Pass123"),
            status="ACTIVE",
            must_change_password=False,
            token_version=1,
        )
        db.add(user)
        await db.flush()
        db.add(
            ProjectMember(project_id=project_id, user_id=int(user.id), role_id=int(role.id))
        )
        await db.commit()
        return int(user.id), CurrentUser(
            id=int(user.id),
            username=user.username,
            display_name=user.display_name,
            roles=frozenset({role_code}),
            permissions=frozenset(ALL_PERMISSION_CODES),
            is_admin=False,
        )


async def _admin_headers(client: httpx.AsyncClient, project_id: int) -> dict[str, str]:
    resp = await client.post(
        "/auth/login",
        json={
            "username": settings.admin_username,
            "password": settings.admin_password,
        },
    )
    assert resp.status_code == 200, resp.text
    return {
        "Authorization": f"Bearer {resp.json()['access_token']}",
        "X-Project-Id": str(project_id),
    }


@pytest.fixture(scope="module")
async def client() -> AsyncIterator[httpx.AsyncClient]:
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url=BASE, timeout=60
        ) as http:
            yield http


# --------------------------------------------------------------------------- #
# A2-01：审批发布与直办统一 forked_from_id 血缘
# --------------------------------------------------------------------------- #
async def test_a2_01_prompt_publish_uses_domain_lineage_parent_and_preview() -> None:
    suffix = _suffix()
    admin = await _admin_user()
    qa = await _project_info(QA_CODE)
    async with open_bypass_session() as db:
        try:
            token = current_project_var.set(qa)
            try:
                # 1) 改名 fork + 内容变化：overwrite=False 也应按血缘回写父模板，不新建重复域模板
                parent = PromptTemplate(
                    code=f"A2P1-{suffix}",
                    name="域父模板原名",
                    template_type="LLM_JUDGE",
                    description="域父模板描述",
                    current_version=1,
                    project_id=None,
                    domain_id=qa.domain_id,
                    is_active=True,
                )
                db.add(parent)
                await db.flush()
                db.add(
                    PromptTemplateVersion(
                        template_id=int(parent.id),
                        version=1,
                        content=f"parent v1 {suffix}",
                        variables=[],
                        changelog="v1",
                        created_by="wp02-test",
                        project_id=None,
                        domain_id=qa.domain_id,
                    )
                )
                source = PromptTemplate(
                    code=f"A2P1-FORK-{suffix}",
                    name="改名 fork 名称",
                    template_type="LLM_JUDGE",
                    description="源描述",
                    current_version=2,
                    project_id=qa.id,
                    domain_id=None,
                    forked_from_id=int(parent.id),
                    forked_from_version=1,
                    is_active=True,
                )
                db.add(source)
                await db.flush()
                db.add_all(
                    [
                        PromptTemplateVersion(
                            template_id=int(source.id),
                            version=1,
                            content=f"fork v1 {suffix}",
                            variables=[],
                            changelog="v1",
                            created_by="wp02-test",
                            project_id=qa.id,
                            domain_id=None,
                        ),
                        PromptTemplateVersion(
                            template_id=int(source.id),
                            version=2,
                            content=f"fork v2 {suffix}",
                            variables=[],
                            changelog="v2",
                            created_by="wp02-test",
                            project_id=qa.id,
                            domain_id=None,
                        ),
                    ]
                )
                await db.flush()

                published = await publish_asset_to_domain(
                    db,
                    PROMPT_SPEC,
                    int(source.id),
                    admin,
                    overwrite=False,
                    complete_pending=False,
                    commit=False,
                )
                assert int(published.id) == int(parent.id)
                assert published.code == f"A2P1-{suffix}"
                assert published.name == "域父模板原名"
                assert published.description == "域父模板描述"
                assert int(published.current_version) == 2
                duplicate = (
                    await db.execute(
                        select(PromptTemplate.id).where(
                            PromptTemplate.project_id.is_(None),
                            PromptTemplate.domain_id == qa.domain_id,
                            PromptTemplate.code == f"A2P1-FORK-{suffix}",
                        )
                    )
                ).scalar_one_or_none()
                assert duplicate is None
                parent_versions = (
                    await db.execute(
                        select(
                            PromptTemplateVersion.version,
                            PromptTemplateVersion.content,
                        )
                        .where(PromptTemplateVersion.template_id == int(parent.id))
                        .order_by(PromptTemplateVersion.version)
                    )
                ).all()
                assert [(int(v), c) for v, c in parent_versions] == [
                    (1, f"parent v1 {suffix}"),
                    (2, f"fork v2 {suffix}"),
                ]

                # 审批预检目标资产也须按血缘解析到父模板（而非按改名 code 查空）
                drafts = await AssetHandler().prepare(
                    db,
                    kind="ASSET_PUBLISH",
                    payload={
                        "resource_type": "prompt_template",
                        "resource_id": int(source.id),
                    },
                    user=admin,
                    project=qa,
                )
                assert len(drafts) == 1
                assert drafts[0].detail_json["target_existing_id"] == int(parent.id)
                assert drafts[0].detail_json["target_exists"] is True

                # 2) 未改名 fork + 内容变化：overwrite=False 不应 409，而是更新既有父模板
                parent2 = PromptTemplate(
                    code=f"A2P1-SAME-{suffix}",
                    name="同码域模板",
                    template_type="LLM_JUDGE",
                    current_version=1,
                    project_id=None,
                    domain_id=qa.domain_id,
                    is_active=True,
                )
                db.add(parent2)
                await db.flush()
                db.add(
                    PromptTemplateVersion(
                        template_id=int(parent2.id),
                        version=1,
                        content=f"same v1 {suffix}",
                        variables=[],
                        changelog="v1",
                        created_by="wp02-test",
                        project_id=None,
                        domain_id=qa.domain_id,
                    )
                )
                source2 = PromptTemplate(
                    code=f"A2P1-SAME-{suffix}",
                    name="未改名 fork",
                    template_type="LLM_JUDGE",
                    current_version=2,
                    project_id=qa.id,
                    domain_id=None,
                    forked_from_id=int(parent2.id),
                    forked_from_version=1,
                    is_active=True,
                )
                db.add(source2)
                await db.flush()
                db.add(
                    PromptTemplateVersion(
                        template_id=int(source2.id),
                        version=2,
                        content=f"same v2 changed {suffix}",
                        variables=[],
                        changelog="v2",
                        created_by="wp02-test",
                        project_id=qa.id,
                        domain_id=None,
                    )
                )
                await db.flush()
                updated = await publish_asset_to_domain(
                    db,
                    PROMPT_SPEC,
                    int(source2.id),
                    admin,
                    overwrite=False,
                    complete_pending=False,
                    commit=False,
                )
                assert int(updated.id) == int(parent2.id)
                assert int(updated.current_version) == 2
                latest = (
                    await db.execute(
                        select(PromptTemplateVersion.content).where(
                            PromptTemplateVersion.template_id == int(parent2.id),
                            PromptTemplateVersion.version == 2,
                        )
                    )
                ).scalar_one()
                assert latest == f"same v2 changed {suffix}"
            finally:
                current_project_var.reset(token)
        finally:
            await db.rollback()


# --------------------------------------------------------------------------- #
# A2-03：verify_case_fact / review_case 退回非 APPROVED 清空 dataset_version
# --------------------------------------------------------------------------- #
async def test_a2_03_revert_non_approved_clears_dataset_version(
    client: httpx.AsyncClient,
) -> None:
    suffix = _suffix()
    qa = await _project_info(QA_CODE)
    headers = await _admin_headers(client, qa.id)
    code = f"A2-03-{suffix}"
    created = await client.post(
        "/cases",
        headers=headers,
        json={
            "code": code,
            "name": "A2-03 退回清冻结版本",
            "case_type": "SINGLE",
            "query": "本期账单金额是多少？",
            "grading_mode": "ANSWER_CONTRACT",
            "input_type": "CLEAR",
            "as_of": "2026-10",
            "answer_envelope": {
                "must": [
                    {"id": "amount", "kind": "scalar", "value": 123.45, "unit": "CNY"},
                    {"id": "due", "kind": "date", "value": "2026-10-31"},
                ],
                "must_not": [
                    {"id": "banned", "kind": "text", "value": "系统错误"}
                ],
                "extras_policy": "lenient",
            },
        },
    )
    assert created.status_code == 200, created.text
    case_id = int(created.json()["id"])
    try:
        for fact_id in ("amount", "due"):
            verified = await client.post(
                f"/cases/{case_id}/facts/{fact_id}/verify",
                headers=headers,
                json={"verification_status": "VERIFIED", "evidence_ref": "gold:1"},
            )
            assert verified.status_code == 200, verified.text

        approved = await client.post(
            f"/cases/{case_id}/review",
            headers=headers,
            json={"review_status": "APPROVED"},
        )
        assert approved.status_code == 200, approved.text
        frozen = await client.post(
            f"/cases/{case_id}/freeze",
            headers=headers,
            json={"dataset_version": "v-a2-03-1"},
        )
        assert frozen.status_code == 200, frozen.text
        assert frozen.json()["dataset_version"] == "v-a2-03-1"

        # 撤销事实验证 → 自动退回 PENDING，同时清空冻结 dataset_version 并写入修订摘要
        revoked = await client.post(
            f"/cases/{case_id}/facts/amount/verify",
            headers=headers,
            json={"verification_status": "NO_EVIDENCE", "note": "取证缺失"},
        )
        assert revoked.status_code == 200, revoked.text
        body = revoked.json()
        assert body["review_status"] == "PENDING"
        assert body["reviewed_by"] is None
        assert body["dataset_version"] is None
        async with open_bypass_session() as db:
            revision = (
                await db.execute(
                    select(RevisionModel)
                    .where(RevisionModel.case_id == case_id)
                    .order_by(RevisionModel.id.desc())
                    .limit(1)
                )
            ).scalar_one()
            assert "事实取证" in (revision.summary or "")
            assert "冻结" in (revision.summary or "")

        # 重新取证 → 通过 → 冻结 → 评审驳回，同样清空 dataset_version
        reverified = await client.post(
            f"/cases/{case_id}/facts/amount/verify",
            headers=headers,
            json={"verification_status": "VERIFIED", "evidence_ref": "gold:1"},
        )
        assert reverified.status_code == 200, reverified.text
        approved2 = await client.post(
            f"/cases/{case_id}/review",
            headers=headers,
            json={"review_status": "APPROVED"},
        )
        assert approved2.status_code == 200, approved2.text
        frozen2 = await client.post(
            f"/cases/{case_id}/freeze",
            headers=headers,
            json={"dataset_version": "v-a2-03-2"},
        )
        assert frozen2.status_code == 200, frozen2.text
        rejected = await client.post(
            f"/cases/{case_id}/review",
            headers=headers,
            json={"review_status": "REJECTED", "note": "事实口径不一致"},
        )
        assert rejected.status_code == 200, rejected.text
        assert rejected.json()["review_status"] == "REJECTED"
        assert rejected.json()["dataset_version"] is None
        async with open_bypass_session() as db:
            revision = (
                await db.execute(
                    select(RevisionModel)
                    .where(RevisionModel.case_id == case_id)
                    .order_by(RevisionModel.id.desc())
                    .limit(1)
                )
            ).scalar_one()
            assert "冻结数据集版本已清空" in (revision.summary or "")

        # 再次通过并冻结 → 评审退回 PENDING 也清空 dataset_version
        approved3 = await client.post(
            f"/cases/{case_id}/review",
            headers=headers,
            json={"review_status": "APPROVED"},
        )
        assert approved3.status_code == 200, approved3.text
        frozen3 = await client.post(
            f"/cases/{case_id}/freeze",
            headers=headers,
            json={"dataset_version": "v-a2-03-3"},
        )
        assert frozen3.status_code == 200, frozen3.text
        pending = await client.post(
            f"/cases/{case_id}/review",
            headers=headers,
            json={"review_status": "PENDING"},
        )
        assert pending.status_code == 200, pending.text
        assert pending.json()["review_status"] == "PENDING"
        assert pending.json()["dataset_version"] is None
    finally:
        await client.delete(f"/cases/{case_id}", headers=headers)


# --------------------------------------------------------------------------- #
# A2-04：CHANGES_REQUESTED 允许 PATCH draft/note 并重提
# --------------------------------------------------------------------------- #
async def test_a2_04_candidate_changes_requested_patch_and_resubmit(
    client: httpx.AsyncClient,
) -> None:
    suffix = _suffix()
    qa = await _project_info(QA_CODE)
    dev = await _project_info(DEV_CODE)
    qa_owner_id, qa_owner = await _make_member_user(
        f"wp02_qa_{suffix}", qa.id, "PROJECT_OWNER"
    )
    dev_owner_id, dev_owner = await _make_member_user(
        f"wp02_dev_{suffix}", dev.id, "PROJECT_OWNER"
    )
    admin = await _admin_user()
    candidate_id: int | None = None
    approval_id: int | None = None
    try:
        draft = {
            "code": f"CAND-A204-{suffix}",
            "name": f"A2-04 候选用例 {suffix}",
            "case_type": "SINGLE",
            "query": "为什么套餐资费扣费异常？",
            "expected_answer": "待补充",
        }
        async with open_bypass_session() as db:
            candidate = CaseCandidate(
                project_id=qa.id,
                source="TRACE",
                raw_question=f"为什么套餐资费扣费异常？{suffix}",
                draft=draft,
                status="NEW",
            )
            db.add(candidate)
            await db.commit()
            candidate_id = int(candidate.id)

        promotion = await case_flow_service.transfer_candidate_to_dev(
            candidate_id, operator=qa_owner, note="首提"
        )
        approval_id = int(promotion.id)
        ap_svc = ApprovalService()

        # PENDING 在途审批：PATCH 仍 409 全锁定
        async with open_bypass_session() as db:
            with pytest.raises(ConflictError):
                await update_candidate(
                    candidate_id,
                    CandidateUpdate(note="PENDING 期间不应成功"),
                    db=db,
                    operator="qa",
                )
            await db.rollback()

        await ap_svc.request_changes(
            approval_id, user=dev_owner, comment="请补充清晰期望口径"
        )

        # CHANGES_REQUESTED：仅允许 draft/note，状态修改仍被拒绝
        async with open_bypass_session() as db:
            with pytest.raises(ConflictError):
                await update_candidate(
                    candidate_id,
                    CandidateUpdate(status="TRIAGED"),
                    db=db,
                    operator="qa",
                )
            await db.rollback()
            with pytest.raises(ConflictError):
                await reject_candidate(
                    candidate_id, note="不应成功", db=db, operator="dev"
                )
            await db.rollback()
            with pytest.raises(ConflictError):
                await promote_candidate(
                    candidate_id,
                    CandidatePromoteRequest(code=f"PROM-A204-{suffix}"),
                    db=db,
                    user=admin,
                )
            await db.rollback()
        with pytest.raises(ConflictError):
            await case_flow_service.transfer_candidate_to_dev(
                candidate_id, operator=qa_owner, note="重复转交不应成功"
            )

        # REST PATCH 修改 draft / note 成功
        patched_draft = {
            **draft,
            "expected_answer": "补充后的清晰预期",
        }
        headers = await _admin_headers(client, qa.id)
        patched = await client.patch(
            f"/candidates/{candidate_id}",
            headers=headers,
            json={"draft": patched_draft, "note": "已补充预期口径"},
        )
        assert patched.status_code == 200, patched.text
        assert (
            patched.json()["draft"]["expected_answer"] == "补充后的清晰预期"
        )
        assert patched.json()["note"] == "已补充预期口径"

        # 申请人重提成功，审批单快照读取到最新 draft，状态回到 PENDING
        resubmitted = await ap_svc.resubmit(
            approval_id, user=qa_owner, comment="已补充"
        )
        assert resubmitted["status"] == "PENDING"
        async with open_bypass_session() as db:
            row = await db.get(ApprovalRequest, approval_id)
            assert row is not None
            detail = row.detail_json or {}
            assert detail["source_snapshot"]["expected_answer"] == "补充后的清晰预期"

        # 重提后再次进入 PENDING 锁，PATCH 恢复 409
        blocked = await client.patch(
            f"/candidates/{candidate_id}",
            headers=headers,
            json={"note": "重提后不应成功"},
        )
        assert blocked.status_code == 409, blocked.text
    finally:
        async with open_bypass_session() as db:
            if approval_id is not None:
                await db.execute(
                    delete(ApprovalRequest).where(ApprovalRequest.id == approval_id)
                )
            if candidate_id is not None:
                await db.execute(
                    delete(CaseCandidate).where(CaseCandidate.id == candidate_id)
                )
            await db.execute(
                delete(ProjectMember).where(
                    ProjectMember.user_id.in_([qa_owner_id, dev_owner_id])
                )
            )
            await db.execute(
                delete(SysUser).where(SysUser.id.in_([qa_owner_id, dev_owner_id]))
            )
            await db.commit()


# --------------------------------------------------------------------------- #
# A2-02：batch_fields 无变化 custom_fields 不标脏、不产生 UPDATE、不改 updated_at
# --------------------------------------------------------------------------- #
async def test_a2_02_batch_fields_noop_custom_fields_no_update() -> None:
    suffix = _suffix()
    project = await _project_info(DEV_CODE)
    user = await _admin_user()
    key = f"a202_{suffix}"
    field_id: int | None = None
    case_id: int | None = None
    async with open_bypass_session() as db:
        try:
            field = await field_service.create_field_definition(
                db,
                data={
                    "key": key,
                    "label": f"A2-02 批量字段 {suffix}",
                    "field_type": "SELECT",
                    "options": [
                        {"value": "A", "label": "A"},
                        {"value": "B", "label": "B"},
                    ],
                },
                project_id=project.id,
                operator=user.username,
            )
            field_id = int(field.id)
            case = CaseModel(
                project_id=project.id,
                code=f"A2-02-{suffix}",
                name="A2-02 无变化批量字段",
                case_type="SINGLE",
                query="测试问题",
                custom_fields={key: "A"},
                current_version=1,
                lineage_key=uuid.uuid4().hex,
            )
            db.add(case)
            await db.commit()
            case_id = int(case.id)
            before_updated_at = case.updated_at
            statements: list[str] = []

            def _before(conn, cursor, statement, parameters, context, executemany) -> None:
                statements.append(" ".join(statement.split()))

            event.listen(engine.sync_engine, "before_cursor_execute", _before)
            try:
                with project_context(project.id, "DEV", bypass_rls=True):
                    result = await batch_fields(
                        BatchFieldsRequest(
                            case_ids=[case_id],
                            custom_fields={key: "A"},
                        ),
                        db=db,
                        user=user,
                        project=project,
                    )
            finally:
                event.remove(engine.sync_engine, "before_cursor_execute", _before)

            assert result.updated == 0
            updates = [
                sql
                for sql in statements
                if sql.lower().startswith("update test_case")
            ]
            assert updates == [], f"无变化 batch_fields 不应产生 UPDATE: {updates}"

            await db.refresh(case)
            assert case.updated_at == before_updated_at
            assert int(case.current_version) == 1
            assert (
                await db.scalar(
                    select(RevisionModel.id)
                    .where(RevisionModel.case_id == case_id)
                    .limit(1)
                )
            ) is None
        finally:
            if case_id is not None:
                await db.execute(delete(CaseModel).where(CaseModel.id == case_id))
            if field_id is not None:
                await db.execute(
                    delete(CaseFieldDefinition).where(
                        CaseFieldDefinition.id == field_id
                    )
                )
            await db.commit()


# --------------------------------------------------------------------------- #
# A2-05：rollback_template 按作用域精确审计与缓存失效
# --------------------------------------------------------------------------- #
async def test_a2_05_prompt_rollback_audit_and_cache_scope(
    client: httpx.AsyncClient,
) -> None:
    suffix = _suffix()
    qa = await _project_info(QA_CODE)
    headers = await _admin_headers(client, qa.id)
    template_ids: list[int] = []
    try:
        async def _create_template(scope: str, code: str, content: str) -> int:
            resp = await client.post(
                "/prompts",
                headers=headers,
                json={
                    "code": code,
                    "name": f"A2-05 {scope} 回滚 {suffix}",
                    "template_type": "LLM_JUDGE",
                    "content": content,
                    "changelog": "v1",
                    "scope": scope,
                },
            )
            assert resp.status_code == 200, resp.text
            tid = int(resp.json()["id"])
            template_ids.append(tid)
            v2 = await client.post(
                f"/prompts/{tid}/versions",
                headers=headers,
                json={
                    "content": f"{content} v2",
                    "changelog": "v2",
                },
            )
            assert v2.status_code == 200, v2.text
            assert int(v2.json()["current_version"]) == 2
            return tid

        async def _rollback(tid: int) -> None:
            resp = await client.post(
                f"/prompts/{tid}/rollback",
                headers=headers,
                json={"target_version": 1, "changelog": "A2-05 回滚"},
            )
            assert resp.status_code == 200, resp.text
            assert int(resp.json()["current_version"]) == 3

        async def _epochs() -> tuple[int, int, int]:
            return (
                await read_cache.get_epoch("l2_p", qa.id),
                await read_cache.get_epoch("l2_d", qa.domain_id),
                await read_cache.get_epoch("l2", "platform"),
            )

        async def _rollback_audit(tid: int) -> SysAuditLog:
            async with open_bypass_session() as db:
                row = (
                    await db.execute(
                        select(SysAuditLog).where(
                            SysAuditLog.action == "prompt:rollback",
                            SysAuditLog.resource_id == str(tid),
                        )
                    )
                ).scalar_one_or_none()
            assert row is not None
            return row

        # STAGE：project 审计 + 仅项目级缓存失效
        stage_id = await _create_template(
            "STAGE",
            f"A2R5-STG-{suffix}",
            f"rollback stage content {suffix}",
        )
        p0, d0, f0 = await _epochs()
        await _rollback(stage_id)
        p1, d1, f1 = await _epochs()
        assert p1 == p0 + 1
        assert d1 == d0
        assert f1 == f0
        stage_audit = await _rollback_audit(stage_id)
        assert stage_audit.project_id == qa.id
        assert stage_audit.domain_id is None

        # DOMAIN：使用资产自身 domain_id 审计 + 仅域级缓存失效
        domain_id = await _create_template(
            "DOMAIN",
            f"A2R5-DOM-{suffix}",
            f"rollback domain content {suffix}",
        )
        p0, d0, f0 = await _epochs()
        await _rollback(domain_id)
        p1, d1, f1 = await _epochs()
        assert p1 == p0
        assert d1 == d0 + 1
        assert f1 == f0
        domain_audit = await _rollback_audit(domain_id)
        assert domain_audit.project_id is None
        assert domain_audit.domain_id == qa.domain_id

        # PLATFORM：无项目/域审计 + 仅平台级缓存失效
        platform_id = await _create_template(
            "PLATFORM",
            f"A2R5-PLT-{suffix}",
            f"rollback platform content {suffix}",
        )
        p0, d0, f0 = await _epochs()
        await _rollback(platform_id)
        p1, d1, f1 = await _epochs()
        assert p1 == p0
        assert d1 == d0
        assert f1 == f0 + 1
        platform_audit = await _rollback_audit(platform_id)
        assert platform_audit.project_id is None
        assert platform_audit.domain_id is None
    finally:
        async with open_bypass_session() as db:
            if template_ids:
                await db.execute(
                    delete(PromptTemplateVersion).where(
                        PromptTemplateVersion.template_id.in_(template_ids)
                    )
                )
                await db.execute(
                    delete(PromptTemplate).where(PromptTemplate.id.in_(template_ids))
                )
                await db.execute(
                    delete(SysAuditLog).where(
                        SysAuditLog.action == "prompt:rollback",
                        SysAuditLog.resource_id.in_(
                            [str(tid) for tid in template_ids]
                        ),
                    )
                )
            await db.commit()


# --------------------------------------------------------------------------- #
# R1-05：显式非 APPROVED PATCH 与 Excel 导入统一清空 dataset_version
# --------------------------------------------------------------------------- #
def _sheet_with_review_status(content: bytes, status: str) -> bytes:
    workbook = load_workbook(BytesIO(content))
    sheet = workbook.active
    headers = [cell.value for cell in sheet[1]]
    col = headers.index("审核状态") + 1
    sheet.cell(row=2, column=col, value=status)
    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


async def test_r1_05_patch_and_excel_import_non_approved_clear_dataset_version(
    client: httpx.AsyncClient,
) -> None:
    suffix = _suffix()
    qa = await _project_info(QA_CODE)
    headers = await _admin_headers(client, qa.id)
    created = await client.post(
        "/cases",
        headers=headers,
        json={
            "code": f"R1-05-{suffix}",
            "name": "R1-05 非 APPROVED 清冻结版本",
            "case_type": "SINGLE",
            "query": "本期账单金额？",
        },
    )
    assert created.status_code == 200, created.text
    case_id = int(created.json()["id"])
    try:
        async def _set_status(status: str, dataset_version: str | None) -> None:
            async with open_bypass_session() as db:
                row = await db.get(CaseModel, case_id)
                assert row is not None
                row.review_status = status
                row.dataset_version = dataset_version
                await db.commit()

        async def _latest_summary() -> str:
            async with open_bypass_session() as db:
                revision = (
                    await db.execute(
                        select(RevisionModel)
                        .where(RevisionModel.case_id == case_id)
                        .order_by(RevisionModel.id.desc())
                        .limit(1)
                    )
                ).scalar_one()
                return revision.summary or ""

        # 1) 显式 PATCH review_status=PENDING（无内容变更）清空冻结版本并写修订摘要
        await _set_status("APPROVED", "patch-v1")
        patched = await client.put(
            f"/cases/{case_id}",
            headers=headers,
            json={"review_status": "PENDING"},
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["review_status"] == "PENDING"
        assert patched.json()["dataset_version"] is None
        assert "冻结数据集版本已清空" in await _latest_summary()

        # 2) 显式 PATCH review_status=REJECTED（无内容变更）同样清空
        await _set_status("APPROVED", "patch-v2")
        rejected = await client.put(
            f"/cases/{case_id}",
            headers=headers,
            json={"review_status": "REJECTED"},
        )
        assert rejected.status_code == 200, rejected.text
        assert rejected.json()["review_status"] == "REJECTED"
        assert rejected.json()["dataset_version"] is None

        # 3) Excel 导入显式改为 PENDING / REJECTED 同样清空冻结版本
        for next_status, frozen in (("PENDING", "excel-v1"), ("REJECTED", "excel-v2")):
            await _set_status("APPROVED", frozen)
            exported = await client.get(
                "/cases/export",
                headers=headers,
                params={"ids": case_id},
            )
            assert exported.status_code == 200, exported.text
            modified = _sheet_with_review_status(exported.content, next_status)
            imported = await client.post(
                "/cases/import",
                headers=headers,
                params={"dry_run": "false", "on_conflict": "upsert"},
                files={
                    "file": (
                        "cases.xlsx",
                        modified,
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    )
                },
            )
            assert imported.status_code == 200, imported.text
            result = imported.json()
            assert result["failed"] == 0, result
            assert result["updated"] == 1, result
            detail = await client.get(f"/cases/{case_id}", headers=headers)
            assert detail.status_code == 200, detail.text
            body = detail.json()
            assert body["review_status"] == next_status
            assert body["dataset_version"] is None
            assert "冻结数据集版本已清空" in await _latest_summary()
    finally:
        await client.delete(f"/cases/{case_id}", headers=headers)


# --------------------------------------------------------------------------- #
# 观察 #10：A2-06 软删自定义字段历史值 API 透传容错
# --------------------------------------------------------------------------- #
async def test_a2_06_soft_deleted_custom_field_history_value_tolerated_by_api(
    client: httpx.AsyncClient,
) -> None:
    suffix = _suffix()
    qa = await _project_info(QA_CODE)
    headers = await _admin_headers(client, qa.id)
    key = f"a206_{suffix}"
    field_id: int | None = None
    case_id: int | None = None
    try:
        created_field = await client.post(
            "/cases/fields",
            headers=headers,
            json={
                "key": key,
                "label": f"A2-06 历史字段 {suffix}",
                "field_type": "TEXT",
            },
        )
        assert created_field.status_code in {200, 201}, created_field.text
        field_id = int(created_field.json()["id"])

        created_case = await client.post(
            "/cases",
            headers=headers,
            json={
                "code": f"R1-A206-{suffix}",
                "name": "A2-06 软删字段历史值",
                "case_type": "SINGLE",
                "query": "测试问题",
                "custom_fields": {key: "历史值"},
            },
        )
        assert created_case.status_code == 200, created_case.text
        case_id = int(created_case.json()["id"])
        assert created_case.json()["custom_fields"][key] == "历史值"

        deleted = await client.delete(
            f"/cases/fields/{field_id}", headers=headers
        )
        assert deleted.status_code == 200, deleted.text

        # 客户端整份回传历史值（未修改该字段）只改名称：后端容忍并保留历史值
        patched = await client.put(
            f"/cases/{case_id}",
            headers=headers,
            json={
                "name": "A2-06 兼容整份回传历史值",
                "custom_fields": {key: "历史值"},
            },
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["custom_fields"][key] == "历史值"

        # 改写已软删字段的值仍必须拒绝
        rejected = await client.put(
            f"/cases/{case_id}",
            headers=headers,
            json={
                "custom_fields": {key: "被篡改的新值"},
            },
        )
        assert rejected.status_code == 422, rejected.text
        assert "已停用" in rejected.text or "不能写入" in rejected.text
    finally:
        if case_id is not None:
            await client.delete(f"/cases/{case_id}", headers=headers)
        if field_id is not None:
            async with open_bypass_session() as db:
                await db.execute(
                    delete(CaseFieldDefinition).where(
                        CaseFieldDefinition.id == field_id
                    )
                )
                await db.commit()


# --------------------------------------------------------------------------- #
# R1-06：候选 -> 审批统一锁序与单次在途审批查询
# --------------------------------------------------------------------------- #
class _RowsResult:
    def __init__(self, rows: list[tuple[int, str]]) -> None:
        self._rows = rows

    def all(self) -> list[tuple[int, str]]:
        return self._rows


class _LockRecordingSession:
    def __init__(self, rows: list[tuple[int, str]]) -> None:
        self.rows = rows
        self.statements: list[str] = []
        self.params: list[dict[str, Any]] = []

    async def execute(self, stmt: Any) -> _RowsResult:
        compiled = stmt.compile(dialect=postgresql.dialect())
        self.statements.append(str(compiled))
        self.params.append(dict(compiled.params))
        return _RowsResult(self.rows)


async def test_r1_06_candidate_inflight_single_query_and_resubmit_lock_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pending_changes = _LockRecordingSession(
        [(1, "PENDING"), (2, "CHANGES_REQUESTED")]
    )
    assert await case_flow_service.lock_candidate_inflight_approvals(
        pending_changes, 42  # type: ignore[arg-type]
    ) == (True, True)
    assert len(pending_changes.statements) == 1
    sql = pending_changes.statements[0]
    assert "FROM approval_request" in sql
    assert "FOR UPDATE" in sql
    assert "approval_request.status IN" in sql
    params_text = str(pending_changes.params[0])
    assert "PENDING" in params_text and "CHANGES_REQUESTED" in params_text

    only_changes = _LockRecordingSession([(2, "CHANGES_REQUESTED")])
    assert await case_flow_service.lock_candidate_inflight_approvals(
        only_changes, 42  # type: ignore[arg-type]
    ) == (False, True)
    assert len(only_changes.statements) == 1

    empty = _LockRecordingSession([])
    assert await case_flow_service.lock_candidate_inflight_approvals(
        empty, 42  # type: ignore[arg-type]
    ) == (False, False)

    service = ApprovalService()
    calls: list[tuple[str, Any]] = []
    row = SimpleNamespace(
        source_candidate_id=55,
        resource_type="case_candidate",
        resource_id=55,
        kind="CASE_PROMOTION",
    )

    async def _fake_load(
        db: Any, approval_id: int, *, for_update: bool = False
    ) -> Any:
        calls.append(("load", for_update))
        if for_update:
            raise RuntimeError("lock-approval")
        return row

    async def _fake_lock_candidate(db: Any, candidate_id: int) -> Any:
        calls.append(("lock_candidate", candidate_id))
        return SimpleNamespace(id=candidate_id)

    monkeypatch.setattr(service, "_load", _fake_load)
    monkeypatch.setattr(
        case_flow_service, "lock_candidate_row_for_update", _fake_lock_candidate
    )
    with pytest.raises(RuntimeError, match="lock-approval"):
        await service.resubmit(
            1, user=await _admin_user(), db=SimpleNamespace()  # type: ignore[arg-type]
        )
    assert calls == [
        ("load", False),
        ("lock_candidate", 55),
        ("load", True),
    ]
