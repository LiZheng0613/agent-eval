"""Phase 4 用例血缘、四道门禁晋级与跨项目 RLS 回归。"""

from __future__ import annotations

import uuid
from datetime import datetime

import httpx
import pytest
from sqlalchemy import delete, event, func, select

from agent_eval.core.config import settings
from agent_eval.core.context import CurrentUser, project_context
from agent_eval.core.exceptions import AppError, ConflictError, ForbiddenError, ValidationError
from agent_eval.core.permissions import ALL_PERMISSION_CODES
from agent_eval.core.security import decode_access_token, hash_password
from agent_eval.db.base import now
from agent_eval.db.session import SessionLocal, engine, open_bypass_session
from agent_eval.main import app
from agent_eval.models.approval import ApprovalRequest as CasePromotion
from agent_eval.models.candidate import CaseCandidate
from agent_eval.models.execution import ExecutionRecord, TurnTrace
from agent_eval.models.gold_query import GoldQuery
from agent_eval.models.prompt_template import PromptTemplate
from agent_eval.models.task import BatchTask
from agent_eval.models.test_case import TestCase as CaseModel
from agent_eval.models.test_case import TestCaseRevision as RevisionModel
from agent_eval.models.user import SysAuditLog, SysRole, SysUser, sys_user_role
from agent_eval.models.workspace import Project, ProjectMember
from agent_eval.services.case_flow import service
from agent_eval.services.revision.snapshot import build_snapshot
from agent_eval.services.storage.hydrate import hydrate_execution_detail, hydrate_turns

pytestmark = pytest.mark.asyncio

DEV_CODE = "ask-bill-dev"
QA_CODE = "ask-bill-qa"
OTHER_CODE = "ask-plan-dev"


@pytest.fixture
async def projects() -> dict[str, int]:
    async with open_bypass_session() as db:
        rows = (
            await db.execute(
                select(Project.code, Project.id).where(
                    Project.code.in_([DEV_CODE, QA_CODE, OTHER_CODE])
                )
            )
        ).all()
        mapping = {row[0]: int(row[1]) for row in rows}
    assert set(mapping) == {DEV_CODE, QA_CODE, OTHER_CODE}
    return mapping


@pytest.fixture
async def operator() -> CurrentUser:
    async with open_bypass_session() as db:
        user_id = await db.scalar(
            select(SysUser.id).where(SysUser.username == settings.admin_username)
        )
    assert user_id is not None
    return CurrentUser(
        id=int(user_id),
        username=settings.admin_username,
        display_name="Phase 4 测试管理员",
        roles=frozenset({"SYSTEM_ADMIN"}),
        permissions=frozenset(ALL_PERMISSION_CODES),
        is_admin=True,
    )


@pytest.fixture
async def reviewer() -> CurrentUser:
    """独立审批账号，避免与提交人相同触发防自批校验。"""
    async with open_bypass_session() as db:
        user = SysUser(
            username=f"pytest_reviewer_{uuid.uuid4().hex[:8]}",
            username_lower=f"pytest_reviewer_{uuid.uuid4().hex[:8]}",
            display_name="独立评审员",
            password_hash=hash_password("TransferPass123"),
            status="ACTIVE",
            must_change_password=False,
            token_version=1,
        )
        user.username_lower = user.username.lower()
        db.add(user)
        await db.flush()
        admin_role = (
            await db.execute(
                select(SysRole).where(SysRole.code == "SYSTEM_ADMIN")
            )
        ).scalar_one()
        await db.execute(
            sys_user_role.insert().values(
                user_id=user.id, role_id=admin_role.id
            )
        )
        await db.commit()
        user_id = user.id
        username = user.username
    try:
        yield CurrentUser(
            id=int(user_id),
            username=username,
            display_name="独立评审员",
            roles=frozenset({"SYSTEM_ADMIN"}),
            permissions=frozenset(ALL_PERMISSION_CODES),
            is_admin=True,
        )
    finally:
        async with open_bypass_session() as db:
            await db.execute(
                sys_user_role.delete().where(sys_user_role.c.user_id == int(user_id))
            )
            await db.execute(delete(SysUser).where(SysUser.id == int(user_id)))
            await db.commit()


@pytest.fixture
async def cleanup():
    case_ids: set[int] = set()
    promotion_ids: set[int] = set()
    yield case_ids, promotion_ids
    if not case_ids and not promotion_ids:
        return
    async with open_bypass_session() as db:
        if promotion_ids:
            await db.execute(
                delete(CasePromotion).where(CasePromotion.id.in_(promotion_ids))
            )
        await db.execute(
            delete(CasePromotion).where(
                CasePromotion.resource_id.in_(case_ids)
                | CasePromotion.result_resource_id.in_(case_ids)
            )
        )
        await db.execute(
            delete(ExecutionRecord).where(ExecutionRecord.case_id.in_(case_ids))
        )
        await db.execute(
            delete(RevisionModel).where(RevisionModel.case_id.in_(case_ids))
        )
        await db.execute(delete(CaseModel).where(CaseModel.id.in_(case_ids)))
        await db.commit()


async def _create_case(
    project_id: int,
    *,
    code: str,
    name: str,
    query: str = "本期账单总额是多少？",
    expected_answer: str = "账单总额为 100.00 元",
    lineage_key: str | None = None,
    case_tier: str = "DEV_WORKING",
) -> tuple[int, str]:
    lineage = lineage_key or uuid.uuid4().hex
    async with open_bypass_session() as db:
        case = CaseModel(
            project_id=project_id,
            code=code,
            name=name,
            description="Phase 4 自动化测试用例",
            case_type="SINGLE",
            status="ACTIVE",
            priority="P1",
            tags=["phase4", "billing"],
            query=query,
            expected_answer=expected_answer,
            expected_rules={
                "amounts": [{"label": "账单总额", "value": 100.0, "tolerance": 0.01}],
                "must_contain": ["100.00"],
            },
            grading_mode="LEGACY",
            input_type="CLEAR",
            current_version=1,
            created_by="pytest-phase4",
            updated_by="pytest-phase4",
            lineage_key=lineage,
            case_tier=case_tier,
            origin_type="MANUAL",
            dedupe_hash=None,
        )
        db.add(case)
        await db.flush()
        db.add(
            RevisionModel(
                case_id=case.id,
                project_id=project_id,
                version=1,
                change_type="CREATE",
                operator="pytest-phase4",
                summary="Phase 4 测试创建",
                snapshot=build_snapshot(case),
            )
        )
        await db.commit()
        return case.id, lineage


async def _add_execution(
    project_id: int,
    case_id: int,
    *,
    status: str,
    case_version: int = 1,
    finished_at: datetime | None = None,
    trace_uid: str | None = None,
) -> int:
    async with open_bypass_session() as db:
        record = ExecutionRecord(
            project_id=project_id,
            trace_uid=trace_uid or str(uuid.uuid4()),
            task_id=None,
            case_id=case_id,
            case_version=case_version,
            source="DEBUG",
            status=status,
            attempt_no=1,
            pass_flag=status == "PASS",
            total_score=90.0 if status == "PASS" else 10.0,
            turns_used=1,
            latency_ms=1200.0,
            started_at=finished_at or now(),
            finished_at=finished_at or now(),
        )
        db.add(record)
        await db.commit()
        return record.id


async def _bump_case(project_id: int, case_id: int, *, name: str, query: str) -> None:
    async with open_bypass_session() as db:
        case = await db.get(CaseModel, case_id)
        assert case is not None
        case.name = name
        case.query = query
        case.updated_by = "pytest-phase4"
        case.current_version += 1
        await db.flush()
        db.add(
            RevisionModel(
                case_id=case.id,
                project_id=project_id,
                version=case.current_version,
                change_type="UPDATE",
                operator="pytest-phase4",
                summary="QA 侧更新",
                snapshot=build_snapshot(case),
            )
        )
        await db.commit()


async def test_pull_diff_sync_roundtrip(
    projects: dict[str, int],
    operator: CurrentUser,
    cleanup,
) -> None:
    case_ids, promotion_ids = cleanup
    dev_id, qa_id = projects[DEV_CODE], projects[QA_CODE]
    stamp = uuid.uuid4().hex[:8]
    qa_case_id, lineage = await _create_case(
        qa_id,
        code=f"P4-QA-{stamp}",
        name="QA 账单口径基线",
        case_tier="QA_BASELINE",
    )
    case_ids.add(qa_case_id)

    upstream = await service.list_upstream_qa_cases(
        dev_id, operator=operator, keyword=f"P4-QA-{stamp}", page_size=50
    )
    assert upstream.total == 1
    item = upstream.items[0]
    assert item.id == qa_case_id
    assert item.paired_dev_case_id is None

    pulled = await service.pull_subset_from_qa(
        dev_id, [qa_case_id], operator=operator, conflict_policy="skip"
    )
    assert pulled.created == 1
    dev_case_id = pulled.items[0].dev_case_id
    assert dev_case_id is not None
    case_ids.add(dev_case_id)

    async with open_bypass_session() as db:
        dev_case = await db.get(CaseModel, dev_case_id)
        assert dev_case is not None
        assert dev_case.lineage_key == lineage
        assert dev_case.upstream_case_id == qa_case_id
        assert dev_case.upstream_revision_version == 1
        assert dev_case.origin_type == "PULLED_FROM_QA"
        assert dev_case.case_tier == "DEV_WORKING"
        revisions = (
            await db.execute(
                select(RevisionModel).where(
                    RevisionModel.case_id == dev_case_id
                )
            )
        ).scalars().all()
        assert len(revisions) == 1
        assert revisions[0].project_id == dev_id

    paired = await service.list_upstream_qa_cases(
        dev_id, operator=operator, keyword=f"P4-QA-{stamp}", page_size=50
    )
    assert paired.items[0].paired_dev_case_id == dev_case_id

    skipped = await service.pull_subset_from_qa(
        dev_id, [qa_case_id], operator=operator, conflict_policy="skip"
    )
    assert skipped.skipped == 1

    await _bump_case(
        qa_id,
        qa_case_id,
        name="QA 账单口径基线 v2",
        query="本期账单总额是多少？请给出明细。",
    )

    updates = await service.check_upstream_updates(dev_id, operator=operator)
    target = next(row for row in updates if row.dev_case_id == dev_case_id)
    assert target.local_version == 1
    assert target.upstream_version == 2

    diff = await service.get_upstream_diff(dev_case_id, operator=operator)
    assert diff.total > 0
    assert any(change["path"] == "name" for change in diff.changes)

    synced = await service.sync_from_upstream(dev_case_id, operator=operator)
    assert synced["version"] == 2
    assert synced["upstream_revision_version"] == 2

    async with open_bypass_session() as db:
        dev_case = await db.get(CaseModel, dev_case_id)
        assert dev_case is not None
        assert dev_case.current_version == 2
        assert dev_case.upstream_revision_version == 2
        assert dev_case.name == "QA 账单口径基线 v2"
        assert dev_case.query.endswith("请给出明细。")
        latest = await db.scalar(
            select(RevisionModel).where(
                RevisionModel.case_id == dev_case_id,
                RevisionModel.version == 2,
            )
        )
        assert latest is not None and latest.project_id == dev_id


async def test_gate3_only_accepts_pass_and_approve_creates_qa_case(
    projects: dict[str, int],
    operator: CurrentUser,
    reviewer: CurrentUser,
    cleanup,
) -> None:
    case_ids, promotion_ids = cleanup
    dev_id, qa_id = projects[DEV_CODE], projects[QA_CODE]
    stamp = uuid.uuid4().hex[:8]
    dev_case_id, _ = await _create_case(
        dev_id, code=f"P4-DEV-{stamp}", name="待晋级账单用例"
    )
    case_ids.add(dev_case_id)

    # 仅有错误态 / 非法 PASSED 记录时 Gate 3 必须失败（R3）。
    await _add_execution(dev_id, dev_case_id, status="FAIL")
    await _add_execution(dev_id, dev_case_id, status="PASSED")
    failed = await service.submit_promotion(
        dev_id, [dev_case_id], operator=operator, note="第一次提交"
    )
    assert len(failed) == 1
    promotion_ids.add(failed[0].id)
    assert failed[0].status == "FAILED_PRECONDITION"
    gate3 = next(
        gate for gate in failed[0].gate_report["gates"] if gate["key"] == "EXECUTION_EVIDENCE"
    )
    assert gate3["passed"] is False

    # 加入合法 PASS 记录后门禁通过，证据被固化。
    pass_id = await _add_execution(dev_id, dev_case_id, status="PASS")
    passed = await service.submit_promotion(
        dev_id, [dev_case_id], operator=operator, note="证据补齐后提交"
    )
    assert len(passed) == 1
    promotion = passed[0]
    promotion_ids.add(promotion.id)
    assert promotion.status == "PENDING"
    assert promotion.gate_report["passed"] is True
    assert promotion.action_type == "CREATE"
    assert promotion.evidence_snapshot["execution_id"] == pass_id
    assert all(gate["passed"] for gate in promotion.gate_report["gates"])

    approved = await service.approve_promotion(
        promotion.id,
        project_id=qa_id,
        reviewer=reviewer,
        comment="基线口径正确，准予合入",
    )
    assert approved.status == "APPROVED"
    assert approved.target_case_id is not None
    case_ids.add(approved.target_case_id)

    async with open_bypass_session() as db:
        target = await db.get(CaseModel, approved.target_case_id)
        assert target is not None
        assert target.project_id == qa_id
        assert target.case_tier == "QA_BASELINE"
        assert target.origin_type == "PROMOTED_FROM_DEV"
        assert target.lineage_key == (await db.get(CaseModel, dev_case_id)).lineage_key
        source = await db.get(CaseModel, dev_case_id)
        assert source is not None
        assert source.upstream_case_id == target.id
        assert source.upstream_revision_version == target.current_version

        target_audit = await db.scalar(
            select(SysAuditLog).where(
                SysAuditLog.project_id == qa_id,
                SysAuditLog.action == "case_promotion:submitted",
                SysAuditLog.resource_id == str(promotion.id),
            )
        )
        assert target_audit is not None
        approved_audits = (
            await db.execute(
                select(SysAuditLog).where(
                    SysAuditLog.action == "case_promotion:approved",
                    SysAuditLog.resource_id == str(promotion.id),
                )
            )
        ).scalars().all()
        assert {row.project_id for row in approved_audits} == {dev_id, qa_id}

    async with open_bypass_session() as db:
        review_queue = await service.list_promotions(
            db, qa_id, direction="review"
        )
    assert review_queue.total >= 1


async def test_request_changes_and_reject_write_source_audit(
    projects: dict[str, int],
    operator: CurrentUser,
    reviewer: CurrentUser,
    cleanup,
) -> None:
    case_ids, promotion_ids = cleanup
    dev_id = projects[DEV_CODE]
    stamp = uuid.uuid4().hex[:8]

    for index, action in enumerate(("changes", "reject"), start=1):
        dev_case_id, _ = await _create_case(
            dev_id,
            code=f"P4-DEV-{stamp}-{index}",
            name=f"评审退回用例 {index}",
        )
        case_ids.add(dev_case_id)
        await _add_execution(dev_id, dev_case_id, status="PASS")
        promotions = await service.submit_promotion(
            dev_id, [dev_case_id], operator=operator, note=f"第 {index} 次提交"
        )
        promotion = promotions[0]
        promotion_ids.add(promotion.id)
        assert promotion.status == "PENDING"

        if action == "changes":
            reviewed = await service.request_changes_promotion(
                promotion.id,
                project_id=projects[QA_CODE],
                reviewer=reviewer,
                comment="请补充明细口径",
            )
            assert reviewed.status == "CHANGES_REQUESTED"
            expected_action = "case_promotion:changes_requested"
        else:
            reviewed = await service.reject_promotion(
                promotion.id,
                project_id=projects[QA_CODE],
                reviewer=reviewer,
                comment="与现有基线重复",
            )
            assert reviewed.status == "REJECTED"
            expected_action = "case_promotion:rejected"

        async with open_bypass_session() as db:
            audit = await db.scalar(
                select(SysAuditLog).where(
                    SysAuditLog.project_id == dev_id,
                    SysAuditLog.action == expected_action,
                    SysAuditLog.resource_id == str(promotion.id),
                )
            )
            assert audit is not None


async def test_case_resubmit_reruns_gates_and_blocks_failed_precondition(
    projects: dict[str, int],
    operator: CurrentUser,
    reviewer: CurrentUser,
    cleanup,
) -> None:
    """R2-P1-02：CHANGES_REQUESTED / STALE 重提必须重跑门禁，失败不得进入 PENDING。"""
    from agent_eval.services.approvals import ApprovalService

    case_ids, promotion_ids = cleanup
    dev_id = projects[DEV_CODE]
    stamp = uuid.uuid4().hex[:8]
    dev_case_id, _ = await _create_case(
        dev_id, code=f"P4-RESUBMIT-{stamp}", name="重提门禁用例"
    )
    case_ids.add(dev_case_id)
    await _add_execution(dev_id, dev_case_id, status="PASS")
    promotions = await service.submit_promotion(
        dev_id, [dev_case_id], operator=operator, note="首次提交"
    )
    promotion_id = promotions[0].id
    promotion_ids.add(promotion_id)
    svc = ApprovalService()
    await svc.request_changes(
        promotion_id, user=reviewer, comment="请修正后重提"
    )
    # 新版本没有 PASS 执行记录：重提阶段必须重新跑门禁并失败。
    await _bump_case(
        dev_id,
        dev_case_id,
        name="重提门禁用例 v2",
        query="本期账单总额是多少？请补充明细。",
    )
    with pytest.raises(AppError) as exc_info:
        await svc.resubmit(promotion_id, user=operator)
    assert exc_info.value.code == "FAILED_PRECONDITION"
    async with open_bypass_session() as db:
        row = await db.get(CasePromotion, promotion_id)
        assert row is not None
        assert row.status == "CHANGES_REQUESTED"
        assert row.source_version == 1
    # 补齐 v2 的 PASS 执行记录后重提成功，并刷新 gate_report。
    await _add_execution(dev_id, dev_case_id, status="PASS", case_version=2)
    detail = await svc.resubmit(promotion_id, user=operator)
    assert detail["status"] == "PENDING"
    assert detail["gate_report"]["passed"] is True
    assert detail["source_version"] == 2
    # STALE 路径：审批人看到源版本漂移后，申请人改源 + 重提也必须重跑门禁。
    await _bump_case(
        dev_id,
        dev_case_id,
        name="重提门禁用例 v3",
        query="本期账单总额是多少？请给出明细与时间。",
    )
    with pytest.raises(ConflictError):
        await svc.approve(promotion_id, user=reviewer)
    async with open_bypass_session() as db:
        row = await db.get(CasePromotion, promotion_id)
        assert row is not None and row.status == "STALE"
        assert (row.gate_report or {}).get("passed") is True
    with pytest.raises(AppError) as stale_exc:
        await svc.resubmit(promotion_id, user=operator)
    assert stale_exc.value.code == "FAILED_PRECONDITION"
    async with open_bypass_session() as db:
        row = await db.get(CasePromotion, promotion_id)
        assert row is not None and row.status == "STALE"
    await _add_execution(dev_id, dev_case_id, status="PASS", case_version=3)
    refreshed = await svc.resubmit(promotion_id, user=operator)
    assert refreshed["status"] == "PENDING"
    assert refreshed["gate_report"]["passed"] is True
    assert refreshed["source_version"] == 3


async def test_case_promotion_rls_visible_to_both_projects(
    projects: dict[str, int],
    operator: CurrentUser,
    cleanup,
) -> None:
    case_ids, promotion_ids = cleanup
    dev_id, qa_id, other_id = projects[DEV_CODE], projects[QA_CODE], projects[OTHER_CODE]
    stamp = uuid.uuid4().hex[:8]
    dev_case_id, _ = await _create_case(
        dev_id, code=f"P4-RLS-{stamp}", name="RLS 晋级单用例"
    )
    case_ids.add(dev_case_id)
    await _add_execution(dev_id, dev_case_id, status="PASS")
    promotions = await service.submit_promotion(
        dev_id, [dev_case_id], operator=operator, note="RLS 双边可见"
    )
    promotion_id = promotions[0].id
    promotion_ids.add(promotion_id)

    async with open_bypass_session() as db:
        domain_map = {
            int(row[0]): int(row[1])
            for row in (
                await db.execute(
                    select(Project.id, Project.domain_id).where(
                        Project.id.in_([dev_id, qa_id, other_id])
                    )
                )
            ).all()
        }
    for project_id, expected in ((dev_id, 1), (qa_id, 1), (other_id, 0)):
        stage = "QA" if project_id == qa_id else "DEV"
        with project_context(
            project_id, stage, domain_id=domain_map[project_id]
        ):
            async with SessionLocal() as db:
                count = await db.scalar(
                    select(func.count())
                    .select_from(CasePromotion)
                    .where(CasePromotion.id == promotion_id)
                )
                assert int(count or 0) == expected


async def test_case_flow_api_roundtrip(
    projects: dict[str, int],
    reviewer: CurrentUser,
    cleanup,
) -> None:
    """API 层：Dev 提交 → QA 列表/详情 → 批准合入。"""
    case_ids, promotion_ids = cleanup
    dev_id, qa_id = projects[DEV_CODE], projects[QA_CODE]
    stamp = uuid.uuid4().hex[:8]
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test/api/v1", timeout=60
        ) as client:
            login = await client.post(
                "/auth/login",
                json={
                    "username": settings.admin_username,
                    "password": settings.admin_password,
                },
            )
            assert login.status_code == 200, login.text
            client.headers["Authorization"] = f"Bearer {login.json()['access_token']}"
            reviewer_login = await client.post(
                "/auth/login",
                json={"username": reviewer.username, "password": "TransferPass123"},
            )
            assert reviewer_login.status_code == 200, reviewer_login.text
            reviewer_headers = {
                "Authorization": f"Bearer {reviewer_login.json()['access_token']}",
                "X-Project-Id": str(qa_id),
            }
            dev_headers = {"X-Project-Id": str(dev_id)}

            created = await client.post(
                "/cases",
                headers=dev_headers,
                json={
                    "code": f"P4-API-{stamp}",
                    "name": "API 流转用例",
                    "case_type": "SINGLE",
                    "query": "本期账单总额是多少？",
                    "expected_answer": "账单总额为 100.00 元",
                },
            )
            assert created.status_code == 200, created.text
            case_id = created.json()["id"]
            case_ids.add(case_id)
            await _add_execution(dev_id, case_id, status="PASS")

            submitted = await client.post(
                "/approvals",
                headers=dev_headers,
                json={
                    "kind": "CASE_PROMOTION",
                    "case_ids": [case_id],
                    "note": "API 测试提交",
                },
            )
            assert submitted.status_code == 200, submitted.text
            promotion = submitted.json()["created"][0]
            promotion_ids.add(promotion["id"])
            assert promotion["status"] == "PENDING"

            listed = await client.get(
                "/approvals",
                headers=dev_headers,
                params={"box": "outgoing", "category": "CASE"},
            )
            assert listed.status_code == 200, listed.text
            assert any(item["id"] == promotion["id"] for item in listed.json()["items"])

            detail = await client.get(
                f"/approvals/{promotion['id']}", headers=dev_headers
            )
            assert detail.status_code == 200, detail.text
            assert "source_snapshot" in detail.json()

            approved = await client.post(
                f"/approvals/{promotion['id']}/approve",
                headers=reviewer_headers,
                json={"comment": "API 评审通过"},
            )
            assert approved.status_code == 200, approved.text
            assert approved.json()["status"] == "APPROVED"
            if approved.json()["target_case_id"]:
                case_ids.add(approved.json()["target_case_id"])


async def test_reviewer_must_be_target_qa_maintainer(
    projects: dict[str, int],
    cleanup,
) -> None:
    """仅在 DEV 是 Owner、在 QA 是 Viewer 的账号必须 403；切到 DEV 头也 403。"""
    case_ids, promotion_ids = cleanup
    dev_id, qa_id = projects[DEV_CODE], projects[QA_CODE]
    stamp = uuid.uuid4().hex[:8]
    username = f"flow_owner_{stamp}"
    password = "FlowOwner_2026!"
    user_id: int | None = None

    dev_case_id, _ = await _create_case(
        dev_id, code=f"P4-OWNER-{stamp}", name="开发 Owner 晋级用例"
    )
    case_ids.add(dev_case_id)
    await _add_execution(dev_id, dev_case_id, status="PASS")

    try:
        async with open_bypass_session() as db:
            owner_role = await db.scalar(
                select(SysRole).where(SysRole.code == "PROJECT_OWNER")
            )
            viewer_role = await db.scalar(
                select(SysRole).where(SysRole.code == "PROJECT_VIEWER")
            )
            assert owner_role is not None and viewer_role is not None
            user = SysUser(
                username=username,
                username_lower=username,
                display_name="开发 Owner / QA Viewer",
                password_hash=hash_password(password),
                status="ACTIVE",
                must_change_password=False,
                token_version=1,
            )
            db.add(user)
            await db.flush()
            user_id = user.id
            db.add(ProjectMember(project_id=dev_id, user_id=user.id, role_id=owner_role.id))
            db.add(ProjectMember(project_id=qa_id, user_id=user.id, role_id=viewer_role.id))
            await db.commit()

        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test/api/v1", timeout=60
            ) as client:
                login = await client.post(
                    "/auth/login", json={"username": username, "password": password}
                )
                assert login.status_code == 200, login.text
                client.headers["Authorization"] = f"Bearer {login.json()['access_token']}"

                submitted = await client.post(
                    "/approvals",
                    headers={"X-Project-Id": str(dev_id)},
                    json={
                        "kind": "CASE_PROMOTION",
                        "case_ids": [dev_case_id],
                        "note": "开发 Owner 提交",
                    },
                )
                assert submitted.status_code == 200, submitted.text
                promotion = submitted.json()["created"][0]
                promotion_ids.add(promotion["id"])
                assert promotion["status"] == "PENDING"

                # P2-07：独立 QA VIEWER / DEV MAINTAINER 账号缺少 case_flow:promote_approve
                # 或不在目标 QA 项目，必须 403；不能仅靠“禁止自审”命中。
                from agent_eval.services.approvals import ApprovalService

                svc = ApprovalService()
                independent: list[tuple[CurrentUser, str]] = []
                try:
                    async with open_bypass_session() as db:
                        for label, project, role_code in (
                            ("qa_viewer", qa_id, "PROJECT_VIEWER"),
                            ("dev_maint", dev_id, "PROJECT_MAINTAINER"),
                        ):
                            role = await db.scalar(
                                select(SysRole).where(SysRole.code == role_code)
                            )
                            assert role is not None
                            user = SysUser(
                                username=f"flow_{label}_{stamp}",
                                username_lower=f"flow_{label}_{stamp}",
                                display_name=label,
                                password_hash=hash_password(password),
                                status="ACTIVE",
                                must_change_password=False,
                                token_version=1,
                            )
                            db.add(user)
                            await db.flush()
                            db.add(
                                ProjectMember(
                                    project_id=project,
                                    user_id=user.id,
                                    role_id=role.id,
                                )
                            )
                            await db.flush()
                            independent.append(
                                (
                                    CurrentUser(
                                        id=int(user.id),
                                        username=user.username,
                                        display_name=label,
                                        roles=frozenset({role_code}),
                                        permissions=frozenset(),
                                        is_admin=False,
                                    ),
                                    label,
                                )
                            )
                        await db.commit()
                    for independent_user, _label in independent:
                        with pytest.raises(ForbiddenError):
                            await svc.approve(
                                promotion["id"], user=independent_user
                            )
                finally:
                    async with open_bypass_session() as db:
                        ids = [user.id for user, _ in independent]
                        if ids:
                            await db.execute(
                                delete(ProjectMember).where(
                                    ProjectMember.user_id.in_(ids)
                                )
                            )
                            await db.execute(
                                delete(SysUser).where(SysUser.id.in_(ids))
                            )
                            await db.commit()

                for action, payload in (
                    ("approve", {"comment": "试图自批"}),
                    ("request-changes", {"comment": "试图退回"}),
                    ("reject", {"comment": "试图拒绝"}),
                ):
                    response = await client.post(
                        f"/approvals/{promotion['id']}/{action}",
                        headers={"X-Project-Id": str(qa_id)},
                        json=payload,
                    )
                    assert response.status_code == 403, (action, response.text)

                # 即使切回 DEV 头（该账号是 Owner），也不允许评审目标 QA 的晋级单。
                wrong_project = await client.post(
                    f"/approvals/{promotion['id']}/approve",
                    headers={"X-Project-Id": str(dev_id)},
                    json={"comment": "错误项目上下文自批"},
                )
                assert wrong_project.status_code == 403, wrong_project.text
    finally:
        if user_id is not None:
            async with open_bypass_session() as db:
                await db.execute(delete(SysUser).where(SysUser.id == user_id))
                await db.commit()


async def test_promotion_create_code_collision_is_conflict_not_500(
    projects: dict[str, int],
    operator: CurrentUser,
    reviewer: CurrentUser,
    cleanup,
) -> None:
    """提交后 QA 期间出现同 code 不同血缘用例，审批必须 409 而非 IntegrityError 500。"""
    case_ids, promotion_ids = cleanup
    dev_id, qa_id = projects[DEV_CODE], projects[QA_CODE]
    stamp = uuid.uuid4().hex[:8]
    code = f"P4-COLLIDE-{stamp}"
    dev_case_id, _ = await _create_case(dev_id, code=code, name="撞名晋级用例")
    case_ids.add(dev_case_id)
    await _add_execution(dev_id, dev_case_id, status="PASS")
    promotions = await service.submit_promotion(
        dev_id, [dev_case_id], operator=operator, note="提交时 QA 尚无同编号用例"
    )
    promotion = promotions[0]
    promotion_ids.add(promotion.id)
    assert promotion.status == "PENDING"

    # 评审期间 QA 新增一条同 code、不同血缘的用例。
    qa_collision_id, _ = await _create_case(
        qa_id,
        code=code,
        name="QA 期间新增的同编号用例",
        lineage_key=uuid.uuid4().hex,
        case_tier="QA_BASELINE",
    )
    case_ids.add(qa_collision_id)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test/api/v1", timeout=60
        ) as client:
            login = await client.post(
                "/auth/login",
                json={
                    "username": settings.admin_username,
                    "password": settings.admin_password,
                },
            )
            assert login.status_code == 200, login.text
            client.headers["Authorization"] = f"Bearer {login.json()['access_token']}"
            reviewer_login = await client.post(
                "/auth/login",
                json={"username": reviewer.username, "password": "TransferPass123"},
            )
            assert reviewer_login.status_code == 200, reviewer_login.text
            response = await client.post(
                f"/approvals/{promotion.id}/approve",
                headers={
                    "Authorization": f"Bearer {reviewer_login.json()['access_token']}",
                    "X-Project-Id": str(qa_id),
                },
                json={"comment": "撞名场景"},
            )
    assert response.status_code == 409, response.text
    assert "编号" in response.text
    assert "IntegrityError" not in response.text


async def test_hydrate_missing_trace_file_degrades_gracefully(
    projects: dict[str, int],
    cleanup,
) -> None:
    """已过期清理的 .json.zst 读取应回退版本快照，不抛 500。"""
    case_ids, _ = cleanup
    dev_id = projects[DEV_CODE]
    stamp = uuid.uuid4().hex[:8]
    case_id, _ = await _create_case(
        dev_id, code=f"P4-MISS-{stamp}", name="Trace 已删降级用例"
    )
    case_ids.add(case_id)
    async with open_bypass_session() as db:
        case = await db.get(CaseModel, case_id)
        assert case is not None
        snapshot = build_snapshot(case)
        missing_ref = (
            f"p_{dev_id}/2026-01/t_adhoc/exec_999999999.json.zst"
        )
        record = ExecutionRecord(
            project_id=dev_id,
            trace_uid=str(uuid.uuid4()),
            task_id=None,
            case_id=case_id,
            case_version=1,
            case_snapshot=None,
            source="DEBUG",
            status="PASS",
            attempt_no=1,
            started_at=now(),
            finished_at=now(),
            trace_blob_ref=missing_ref,
        )
        db.add(record)
        await db.flush()
        turn = TurnTrace(
            project_id=dev_id,
            execution_id=record.id,
            turn_index=1,
            query="已删 Trace 的轮次",
            trace_blob_ref=missing_ref,
        )
        db.add(turn)
        await db.commit()
        record_id = record.id

    async with SessionLocal() as db:
        record = await db.get(ExecutionRecord, record_id)
        assert record is not None
        turns = (
            await db.execute(
                select(TurnTrace).where(TurnTrace.execution_id == record_id)
            )
        ).scalars().all()
        assert await hydrate_turns(turns) == 0
        hydrated = await hydrate_execution_detail(db, record, turns)
        assert hydrated.case_snapshot == snapshot
        assert hydrated.trace_blob_ref == missing_ref


async def test_download_ticket_locks_project_and_blocks_cross_project(
    projects: dict[str, int],
    cleanup,
) -> None:
    """短时下载票据签名锁定 project_id：不带 Header 正确下载，跨项目 403/404。"""
    dev_id, qa_id = projects[DEV_CODE], projects[QA_CODE]
    stamp = uuid.uuid4().hex[:8]
    task_ids: list[int] = []
    async with open_bypass_session() as db:
        for project_id, suffix in ((dev_id, "DEV"), (qa_id, "QA")):
            task = BatchTask(
                project_id=project_id,
                code=f"P4-TICKET-{suffix}-{stamp}",
                name=f"下载票据 {suffix}",
                status="COMPLETED",
                task_role="RUN",
                case_ids=[],
                total_cases=0,
            )
            db.add(task)
            await db.flush()
            task_ids.append(task.id)
        await db.commit()
    dev_task_id, qa_task_id = task_ids

    try:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test/api/v1", timeout=60
            ) as client:
                login = await client.post(
                    "/auth/login",
                    json={
                        "username": settings.admin_username,
                        "password": settings.admin_password,
                    },
                )
                assert login.status_code == 200, login.text
                client.headers["Authorization"] = f"Bearer {login.json()['access_token']}"
                issued = await client.post(
                    "/auth/download-ticket",
                    headers={"X-Project-Id": str(dev_id)},
                )
                assert issued.status_code == 200, issued.text
                ticket = issued.json()["ticket"]
                assert issued.json()["project_id"] == dev_id
                payload = decode_access_token(ticket)
                assert payload["scope"] == "download"
                assert payload["project_id"] == dev_id

            async with httpx.AsyncClient(
                transport=transport, base_url="http://test/api/v1", timeout=60
            ) as anon:
                # 不传 X-Project-Id：票据自身项目作为 RLS 上下文。
                own = await anon.get(
                    f"/tasks/{dev_task_id}/export",
                    params={"ticket": ticket, "format": "jsonl"},
                )
                assert own.status_code == 200, own.text

                cross = await anon.get(
                    f"/tasks/{qa_task_id}/export",
                    params={"ticket": ticket, "format": "jsonl"},
                )
                assert cross.status_code == 404, cross.text

                mismatch = await anon.get(
                    f"/tasks/{dev_task_id}/export",
                    params={"ticket": ticket, "format": "jsonl"},
                    headers={"X-Project-Id": str(qa_id)},
                )
                assert mismatch.status_code == 403, mismatch.text
    finally:
        async with open_bypass_session() as db:
            await db.execute(delete(BatchTask).where(BatchTask.id.in_(task_ids)))
            await db.commit()


async def test_remap_references_keeps_shared_and_resolves_stage_by_code(
    projects: dict[str, int],
) -> None:
    """跨空间重映射：共享模板保留原 ID，STAGE 私有模板按目标就近优先级重解析。"""
    suffix = uuid.uuid4().hex[:8]
    code = f"REMAP-JUDGE-{suffix}"
    dev_id = projects[DEV_CODE]
    qa_id = projects[QA_CODE]

    async with open_bypass_session() as db:
        dev = await db.get(Project, dev_id)
        assert dev is not None
        domain_tpl = PromptTemplate(
            code=code,
            name="业务域裁判",
            template_type="LLM_JUDGE",
            project_id=None,
            domain_id=dev.domain_id,
        )
        platform_tpl = PromptTemplate(
            code=code,
            name="平台裁判",
            template_type="LLM_JUDGE",
            project_id=None,
            domain_id=None,
        )
        dev_stage_tpl = PromptTemplate(
            code=code,
            name="DEV 阶段裁判",
            template_type="LLM_JUDGE",
            project_id=dev_id,
            domain_id=None,
        )
        qa_stage_tpl = PromptTemplate(
            code=code,
            name="QA 阶段裁判",
            template_type="LLM_JUDGE",
            project_id=qa_id,
            domain_id=None,
        )
        db.add_all([domain_tpl, platform_tpl, dev_stage_tpl, qa_stage_tpl])
        await db.commit()
        ids = {
            "domain": domain_tpl.id,
            "platform": platform_tpl.id,
            "dev_stage": dev_stage_tpl.id,
            "qa_stage": qa_stage_tpl.id,
        }

    try:
        async with open_bypass_session() as db:
            kept_domain = await service._remap_references(
                db, {"judge_template_id": ids["domain"]}, qa_id
            )
            assert kept_domain["judge_template_id"] == ids["domain"]

            kept_platform = await service._remap_references(
                db, {"judge_template_id": ids["platform"]}, qa_id
            )
            assert kept_platform["judge_template_id"] == ids["platform"]

            remapped_stage = await service._remap_references(
                db, {"judge_template_id": ids["dev_stage"]}, qa_id
            )
            assert remapped_stage["judge_template_id"] == ids["qa_stage"]
    finally:
        async with open_bypass_session() as db:
            await db.execute(
                delete(PromptTemplate).where(PromptTemplate.id.in_(ids.values()))
            )
            await db.commit()


async def _make_member_user(
    username: str, project_id: int, role_code: str
) -> tuple[int, CurrentUser]:
    async with open_bypass_session() as db:
        role = (
            await db.execute(select(SysRole).where(SysRole.code == role_code))
        ).scalar_one()
        user = SysUser(
            username=username,
            username_lower=username,
            display_name=username,
            password_hash=hash_password("TransferPass123"),
            status="ACTIVE",
            must_change_password=False,
            token_version=1,
        )
        db.add(user)
        await db.flush()
        db.add(
            ProjectMember(project_id=project_id, user_id=user.id, role_id=role.id)
        )
        await db.commit()
        return user.id, CurrentUser(
            id=user.id,
            username=user.username,
            display_name=user.display_name,
            roles=frozenset({role_code}),
            permissions=ALL_PERMISSION_CODES,
            is_admin=False,
        )


async def test_qa_to_dev_transfer_and_candidate_flow(projects: dict[str, int]) -> None:
    """QA→DEV 下发、禁止自批、DEV 审批合入与候选坏例转交。"""
    suffix = uuid.uuid4().hex[:8]
    dev_id = projects[DEV_CODE]
    qa_id = projects[QA_CODE]
    qa_owner_id, qa_owner = await _make_member_user(
        f"qa_owner_{suffix}", qa_id, "PROJECT_OWNER"
    )
    dev_owner_id, dev_owner = await _make_member_user(
        f"dev_owner_{suffix}", dev_id, "PROJECT_OWNER"
    )
    case_ids: set[int] = set()
    promotion_ids: set[int] = set()
    candidate_ids: set[int] = set()
    try:
        qa_case_id, qa_case_code = await _create_case(
            qa_id,
            code=f"QA-SEND-{suffix}",
            name="QA 下发用例",
            case_tier="QA_BASELINE",
        )
        case_ids.add(qa_case_id)
        await _add_execution(
            qa_id, qa_case_id, status="PASS", trace_uid="trace-failed-qa"
        )
        await _add_execution(
            qa_id, qa_case_id, status="FAIL", trace_uid="trace-candidate-qa"
        )
        promotions = await service.submit_promotion(
            qa_id,
            [qa_case_id],
            operator=qa_owner,
            note="测试主动下发",
            attached_trace_uid="trace-failed-qa",
        )
        promotion = promotions[0]
        promotion_ids.add(promotion.id)
        assert promotion.direction == "QA_TO_DEV"
        assert promotion.status == "PENDING"
        assert promotion.attached_trace_uid == "trace-failed-qa"

        with pytest.raises(ForbiddenError):
            await service.approve_promotion(
                promotion.id,
                project_id=qa_id,
                reviewer=qa_owner,
                comment="测试自批",
            )

        approved = await service.approve_promotion(
            promotion.id,
            project_id=dev_id,
            reviewer=dev_owner,
            comment="开发接收",
        )
        assert approved.status == "APPROVED"
        assert approved.target_case_id is not None
        async with open_bypass_session() as db:
            target = await db.get(CaseModel, approved.target_case_id)
            assert target is not None
            assert target.project_id == dev_id
            assert target.case_tier == "DEV_WORKING"
            assert target.origin_type == "PULLED_FROM_QA"
            assert target.upstream_case_id == qa_case_id
            assert target.lineage_key is not None

        # 候选坏例转交
        async with open_bypass_session() as db:
            candidate = CaseCandidate(
                project_id=qa_id,
                source="TRACE",
                raw_question="为什么账单金额不一致？",
                trace_uid="trace-candidate-qa",
                draft={
                    "code": f"QA-CAND-{suffix}",
                    "name": "候选坏例",
                    "case_type": "SINGLE",
                    "query": "为什么账单金额不一致？",
                    "expected_answer": "待开发确认",
                },
                status="NEW",
            )
            db.add(candidate)
            await db.commit()
            candidate_id = candidate.id
            candidate_ids.add(candidate_id)
        transferred = await service.transfer_candidate_to_dev(
            candidate_id, operator=qa_owner, note="请开发复现"
        )
        promotion_ids.add(transferred.id)
        assert transferred.direction == "QA_TO_DEV"
        assert transferred.source_candidate_id == candidate_id
        assert transferred.attached_trace_uid == "trace-candidate-qa"

        accepted = await service.approve_promotion(
            transferred.id,
            project_id=dev_id,
            reviewer=dev_owner,
            comment="已复现并接收",
        )
        assert accepted.status == "APPROVED"
        async with open_bypass_session() as db:
            target = await db.get(CaseModel, accepted.target_case_id)
            assert target is not None
            assert target.origin_type == "MINED_FROM_TRACE"
            assert target.case_tier == "DEV_WORKING"
            candidate_row = await db.get(CaseCandidate, candidate_id)
            assert candidate_row is not None
            assert candidate_row.status == "PROMOTED"
    finally:
        async with open_bypass_session() as db:
            await db.execute(
                delete(CasePromotion).where(CasePromotion.id.in_(promotion_ids))
            )
            await db.execute(
                delete(CaseModel).where(
                    CaseModel.project_id.in_([dev_id, qa_id]),
                    CaseModel.code.like(f"%-{suffix}"),
                )
            )
            await db.execute(
                delete(CaseCandidate).where(CaseCandidate.id.in_(candidate_ids))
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



async def test_promotion_withdraw_and_duplicate_guard(projects: dict[str, int]) -> None:
    """B6：同一源用例禁止并发重复提单；发起方可撤回待审单。"""
    suffix = uuid.uuid4().hex[:8]
    dev_id = projects[DEV_CODE]
    qa_id = projects[QA_CODE]
    qa_owner_id, qa_owner = await _make_member_user(
        f"qa_withdraw_{suffix}", qa_id, "PROJECT_OWNER"
    )
    case_ids: set[int] = set()
    promotion_ids: set[int] = set()
    try:
        qa_case_id, _ = await _create_case(
            qa_id,
            code=f"QA-WITHDRAW-{suffix}",
            name="撤回校验用例",
            case_tier="QA_BASELINE",
        )
        case_ids.add(qa_case_id)

        promotion = (
            await service.submit_promotion(
                qa_id, [qa_case_id], operator=qa_owner, note="待撤回"
            )
        )[0]
        promotion_ids.add(promotion.id)

        with pytest.raises(ConflictError):
            await service.submit_promotion(
                qa_id, [qa_case_id], operator=qa_owner, note="重复提交"
            )

        withdrawn = await service.withdraw_promotion(
            promotion.id, project_id=qa_id, operator=qa_owner
        )
        assert withdrawn.status == "WITHDRAWN"

        with pytest.raises(ConflictError):
            await service.approve_promotion(
                promotion.id,
                project_id=dev_id,
                reviewer=qa_owner,
                comment="撤回后不应再可审批",
            )
    finally:
        async with open_bypass_session() as db:
            await db.execute(
                delete(CasePromotion).where(CasePromotion.id.in_(promotion_ids))
            )
            await db.execute(
                delete(CaseModel).where(CaseModel.id.in_(case_ids))
            )
            await db.execute(
                delete(ProjectMember).where(ProjectMember.user_id == qa_owner_id)
            )
            await db.execute(delete(SysUser).where(SysUser.id == qa_owner_id))
            await db.commit()


async def test_promotion_evidence_trace_reads_cross_stage_by_uid(
    projects: dict[str, int],
) -> None:
    """B5：目标项目审批人可按流转单受控读取对方空间 Trace，过期时优雅降级。"""
    suffix = uuid.uuid4().hex[:8]
    dev_id = projects[DEV_CODE]
    qa_id = projects[QA_CODE]
    trace_uid = f"trace-adopt-{suffix}"
    qa_domain_id: int | None = None
    case_id: int | None = None
    promotion_id: int | None = None
    execution_id: int | None = None
    try:
        case_id, case_code = await _create_case(
            qa_id, code=f"QA-TRACE-{suffix}", name="跨阶段 Trace 用例"
        )
        async with open_bypass_session() as db:
            qa_project = await db.get(Project, qa_id)
            assert qa_project is not None
            qa_domain_id = int(qa_project.domain_id)
            missing_ref = f"p_{qa_id}/2026-01/t_adhoc/exec_999999999.json.zst"
            record = ExecutionRecord(
                project_id=qa_id,
                trace_uid=trace_uid,
                task_id=None,
                case_id=case_id,
                case_version=1,
                case_snapshot={"code": case_code, "name": "跨阶段 Trace 用例"},
                source="DEBUG",
                status="FAIL",
                pass_flag=False,
                total_score=42.0,
                attempt_no=1,
                started_at=now(),
                finished_at=now(),
                trace_blob_ref=missing_ref,
            )
            db.add(record)
            await db.flush()
            db.add(
                TurnTrace(
                    project_id=qa_id,
                    execution_id=record.id,
                    turn_index=1,
                    query="跨阶段问题",
                    final_answer="跨阶段回答",
                    trace_blob_ref=missing_ref,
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
                resource_id=case_id,
                source_version=1,
                title="跨阶段 Trace 用例",
                summary="跨阶段 Trace 用例",
                requested_by_name="qa_owner",
                detail_json={
                    "direction": "QA_TO_DEV",
                    "action_type": "UPDATE",
                    "attached_trace_uid": trace_uid,
                    "source_snapshot": {
                        "code": case_code,
                        "name": "跨阶段 Trace 用例",
                    },
                },
            )
            db.add(promotion)
            await db.flush()
            execution_id = record.id
            promotion_id = promotion.id
            await db.commit()

        evidence = await service.get_promotion_evidence_trace(
            promotion_id, project_id=dev_id
        )
        assert evidence.project_code == QA_CODE
        assert evidence.trace_uid == trace_uid
        assert evidence.trace_expired is True
        assert evidence.case_code == case_code
        assert evidence.turns and evidence.turns[0]["query"] == "跨阶段问题"
        assert evidence.turns[0]["final_answer"] == "跨阶段回答"
    finally:
        async with open_bypass_session() as db:
            if promotion_id is not None:
                await db.execute(
                    delete(CasePromotion).where(CasePromotion.id == promotion_id)
                )
            if execution_id is not None:
                await db.execute(
                    delete(TurnTrace).where(TurnTrace.execution_id == execution_id)
                )
                await db.execute(
                    delete(ExecutionRecord).where(ExecutionRecord.id == execution_id)
                )
            if case_id is not None:
                await db.execute(delete(CaseModel).where(CaseModel.id == case_id))
            await db.commit()

async def test_self_approval_forbidden_for_dual_project_member(
    projects: dict[str, int],
) -> None:
    """P0-2：同一用户同时属于 DEV/QA 时，也不能审批自己发起的流转单。"""
    suffix = uuid.uuid4().hex[:8]
    dev_id = projects[DEV_CODE]
    qa_id = projects[QA_CODE]
    user_id: int | None = None
    case_ids: set[int] = set()
    promotion_ids: set[int] = set()
    try:
        async with open_bypass_session() as db:
            qa_role = (
                await db.execute(
                    select(SysRole).where(SysRole.code == "PROJECT_OWNER")
                )
            ).scalar_one()
            user = SysUser(
                username=f"dual_owner_{suffix}",
                username_lower=f"dual_owner_{suffix}",
                display_name=f"dual_owner_{suffix}",
                password_hash=hash_password("TransferPass123"),
                status="ACTIVE",
                must_change_password=False,
                token_version=1,
            )
            db.add(user)
            await db.flush()
            for project_id in (qa_id, dev_id):
                db.add(
                    ProjectMember(
                        project_id=project_id, user_id=user.id, role_id=qa_role.id
                    )
                )
            await db.commit()
            user_id = user.id
            operator = CurrentUser(
                id=user.id,
                username=user.username,
                display_name=user.display_name,
                roles=frozenset({"PROJECT_OWNER"}),
                permissions=ALL_PERMISSION_CODES,
                is_admin=False,
            )

        qa_case_id, _ = await _create_case(
            qa_id, code=f"QA-SELF-{suffix}", name="防自批用例", case_tier="QA_BASELINE"
        )
        case_ids.add(qa_case_id)
        promotion = (
            await service.submit_promotion(
                qa_id, [qa_case_id], operator=operator, note="同一账号提交"
            )
        )[0]
        promotion_ids.add(promotion.id)

        with pytest.raises(ForbiddenError) as exc_info:
            await service.approve_promotion(
                promotion.id,
                project_id=dev_id,
                reviewer=operator,
                comment="自己批自己",
            )
        assert exc_info.value.code == "SELF_APPROVAL_FORBIDDEN"
    finally:
        async with open_bypass_session() as db:
            await db.execute(
                delete(CasePromotion).where(CasePromotion.id.in_(promotion_ids))
            )
            await db.execute(delete(CaseModel).where(CaseModel.id.in_(case_ids)))
            if user_id is not None:
                await db.execute(
                    delete(ProjectMember).where(ProjectMember.user_id == user_id)
                )
                await db.execute(delete(SysUser).where(SysUser.id == user_id))
            await db.commit()


async def test_gold_query_follows_qa_to_dev_transfer(
    projects: dict[str, int],
) -> None:
    """P1-2：取证 SQL 证据随用例流转在目标空间重建。"""
    suffix = uuid.uuid4().hex[:8]
    qa_id = projects[QA_CODE]
    dev_id = projects[DEV_CODE]
    qa_user_id, qa_owner = await _make_member_user(
        f"gold_qa_{suffix}", qa_id, "PROJECT_OWNER"
    )
    dev_user_id, dev_owner = await _make_member_user(
        f"gold_dev_{suffix}", dev_id, "PROJECT_OWNER"
    )
    case_ids: set[int] = set()
    promotion_ids: set[int] = set()
    try:
        qa_case_id, _ = await _create_case(
            qa_id, code=f"QA-GOLD-{suffix}", name="取证 SQL 随行用例"
        )
        case_ids.add(qa_case_id)
        async with open_bypass_session() as db:
            db.add(
                GoldQuery(
                    project_id=qa_id,
                    case_id=qa_case_id,
                    origin="CAPABILITY",
                    fact_ids=["amount"],
                    query_text="MATCH (b:Bill) RETURN b.amount AS amount",
                    columns=["amount"],
                    rows=[{"amount": 123.45}],
                    row_count=1,
                    is_active=True,
                )
            )
            await db.commit()

        promotion = (
            await service.submit_promotion(
                qa_id, [qa_case_id], operator=qa_owner, note="带取证证据下发"
            )
        )[0]
        promotion_ids.add(promotion.id)
        accepted = await service.approve_promotion(
            promotion.id,
            project_id=dev_id,
            reviewer=dev_owner,
            comment="接收取证证据",
        )
        async with open_bypass_session() as db:
            target = await db.get(CaseModel, accepted.target_case_id)
            assert target is not None
            gold = (
                await db.execute(
                    select(GoldQuery).where(GoldQuery.case_id == target.id)
                )
            ).scalar_one_or_none()
            assert gold is not None
            assert gold.project_id == dev_id
            assert gold.query_text == "MATCH (b:Bill) RETURN b.amount AS amount"
            assert gold.rows == [{"amount": 123.45}]
    finally:
        async with open_bypass_session() as db:
            await db.execute(
                delete(GoldQuery).where(GoldQuery.case_id.in_(case_ids))
            )
            await db.execute(
                delete(CasePromotion).where(CasePromotion.id.in_(promotion_ids))
            )
            await db.execute(delete(CaseModel).where(CaseModel.id.in_(case_ids)))
            await db.execute(
                delete(CaseModel).where(
                    CaseModel.project_id == dev_id,
                    CaseModel.code.like(f"%-{suffix}"),
                )
            )
            await db.execute(
                delete(ProjectMember).where(
                    ProjectMember.user_id.in_([qa_user_id, dev_user_id])
                )
            )
            await db.execute(
                delete(SysUser).where(SysUser.id.in_([qa_user_id, dev_user_id]))
            )
            await db.commit()

async def test_gold_query_sync_updates_rows_and_deactivates_removed(
    projects: dict[str, int],
) -> None:
    """P1：同签名 GoldQuery 刷新取证结果；源侧移除后目标侧置 inactive。"""
    suffix = uuid.uuid4().hex[:8]
    dev_id = projects[DEV_CODE]
    case_id, _ = await _create_case(
        dev_id, code=f"DEV-GOLD-SYNC-{suffix}", name="目标取证对齐用例"
    )
    try:
        async with open_bypass_session() as db:
            target_project = await db.get(Project, dev_id)
            assert target_project is not None
            target_case = await db.get(CaseModel, case_id)
            assert target_case is not None
            db.add(
                GoldQuery(
                    project_id=dev_id,
                    case_id=case_id,
                    origin="CAPABILITY",
                    fact_ids=["old"],
                    query_text="MATCH (b:Bill) RETURN b.amount AS amount",
                    columns=["amount"],
                    rows=[{"amount": 1.0}],
                    row_count=1,
                    is_active=True,
                )
            )
            await db.commit()

        snapshot = {
            "gold_queries": [
                {
                    "origin": "CAPABILITY",
                    "query_text": "MATCH (b:Bill) RETURN b.amount AS amount",
                    "capability_version": None,
                    "fact_ids": ["amount"],
                    "columns": ["amount"],
                    "rows": [{"amount": 123.45}],
                    "row_count": 1,
                    "truncated": False,
                }
            ]
        }
        async with open_bypass_session() as db:
            target_project = await db.get(Project, dev_id)
            target_case = await db.get(CaseModel, case_id)
            assert target_project is not None and target_case is not None
            await service._sync_transferred_gold_queries(
                db, snapshot, target_case, target_project
            )
            await db.commit()
        async with open_bypass_session() as db:
            gold = (
                await db.execute(
                    select(GoldQuery).where(GoldQuery.case_id == case_id)
                )
            ).scalar_one()
            assert gold.is_active is True
            assert gold.rows == [{"amount": 123.45}]
            assert gold.fact_ids == ["amount"]

        async with open_bypass_session() as db:
            target_project = await db.get(Project, dev_id)
            target_case = await db.get(CaseModel, case_id)
            assert target_project is not None and target_case is not None
            await service._sync_transferred_gold_queries(
                db, {"gold_queries": []}, target_case, target_project
            )
            await db.commit()
        async with open_bypass_session() as db:
            gold = (
                await db.execute(
                    select(GoldQuery).where(GoldQuery.case_id == case_id)
                )
            ).scalar_one()
            assert gold.is_active is False
    finally:
        async with open_bypass_session() as db:
            await db.execute(delete(GoldQuery).where(GoldQuery.case_id == case_id))
            await db.execute(delete(CaseModel).where(CaseModel.id == case_id))
            await db.commit()


async def test_candidate_missing_trace_does_not_block_transfer(
    projects: dict[str, int],
) -> None:
    """P1：历史候选的 trace 已被清理时，不应阻断转交。"""
    suffix = uuid.uuid4().hex[:8]
    qa_id = projects[QA_CODE]
    qa_user_id, qa_owner = await _make_member_user(
        f"cand_trace_{suffix}", qa_id, "PROJECT_OWNER"
    )
    candidate_id: int | None = None
    promotion_ids: set[int] = set()
    try:
        async with open_bypass_session() as db:
            candidate = CaseCandidate(
                project_id=qa_id,
                source="TRACE",
                raw_question="历史 Trace 已清理的候选",
                trace_uid=f"missing-trace-{suffix}",
                draft={
                    "code": f"QA-MISSING-TRACE-{suffix}",
                    "name": "历史 Trace 已清理的候选",
                    "case_type": "SINGLE",
                    "query": "历史 Trace 已清理的候选",
                },
                status="NEW",
            )
            db.add(candidate)
            await db.commit()
            candidate_id = candidate.id
        promotion = await service.transfer_candidate_to_dev(
            candidate_id, operator=qa_owner, note="Trace 已清理仍可转交"
        )
        promotion_ids.add(promotion.id)
        assert promotion.attached_trace_uid is None
    finally:
        async with open_bypass_session() as db:
            await db.execute(
                delete(CasePromotion).where(CasePromotion.id.in_(promotion_ids))
            )
            if candidate_id is not None:
                await db.execute(
                    delete(CaseCandidate).where(CaseCandidate.id == candidate_id)
                )
            await db.execute(
                delete(ProjectMember).where(ProjectMember.user_id == qa_user_id)
            )
            await db.execute(delete(SysUser).where(SysUser.id == qa_user_id))
            await db.commit()


async def test_update_approval_locks_target_case_row(
    projects: dict[str, int],
    operator: CurrentUser,
    reviewer: CurrentUser,
    cleanup,
) -> None:
    """P3-03：对已有 QA 目标用例的更新审批必须对其加行锁（SELECT ... FOR UPDATE）。"""
    case_ids, promotion_ids = cleanup
    dev_id, qa_id = projects[DEV_CODE], projects[QA_CODE]
    stamp = uuid.uuid4().hex[:8]
    dev_case_id, lineage = await _create_case(
        dev_id, code=f"P3-DEV-{stamp}", name="并发锁验证用例"
    )
    case_ids.add(dev_case_id)
    await _add_execution(dev_id, dev_case_id, status="PASS")

    # 第一次审批：创建 QA 基线用例
    first = await service.submit_promotion(dev_id, [dev_case_id], operator=operator, note="首次提交")
    promotion_ids.add(first[0].id)
    created = await service.approve_promotion(
        first[0].id, project_id=qa_id, reviewer=reviewer, comment="创建基线"
    )
    target_case_id = created.target_case_id
    assert target_case_id is not None
    case_ids.add(target_case_id)

    # DEV 用例产生新版本并重新提交 → UPDATE 流转单
    async with open_bypass_session() as db:
        dev_case = await db.get(CaseModel, dev_case_id)
        assert dev_case is not None
        dev_case.name = "并发锁验证用例 v2"
        dev_case.query = "本期账单总额是多少？请给出明细。"
        dev_case.current_version += 1
        await db.flush()
        db.add(
            RevisionModel(
                case_id=dev_case.id,
                project_id=dev_id,
                version=dev_case.current_version,
                change_type="UPDATE",
                operator="pytest-phase4",
                summary="DEV v2",
                snapshot=build_snapshot(dev_case),
            )
        )
        await db.commit()
    await _add_execution(dev_id, dev_case_id, status="PASS", case_version=2)
    second = await service.submit_promotion(dev_id, [dev_case_id], operator=operator, note="第二次提交")
    assert second[0].status == "PENDING", second[0].gate_report
    assert len(second) == 1 and second[0].action_type == "UPDATE"
    promotion_ids.add(second[0].id)

    statements: list[str] = []

    def _before(conn, cursor, statement, parameters, context, executemany) -> None:
        statements.append(" ".join(statement.split()))

    event.listen(engine.sync_engine, "before_cursor_execute", _before)
    try:
        approved = await service.approve_promotion(
            second[0].id, project_id=qa_id, reviewer=reviewer, comment="更新基线"
        )
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", _before)
    assert approved.status == "APPROVED"
    assert approved.target_case_id == target_case_id
    locked = [
        sql
        for sql in statements
        if "FROM test_case" in sql and "FOR UPDATE" in sql
    ]
    assert locked, "更新审批应对目标 QA 用例执行 SELECT ... FOR UPDATE"


async def test_promotion_approved_notifies_source_submitter(
    projects: dict[str, int],
    operator: CurrentUser,
    reviewer: CurrentUser,
    cleanup,
) -> None:
    """P1-07：DEV→QA 审批通过后，通知必须投递到源项目提交人。"""
    from agent_eval.models.notification import NotificationDelivery, NotificationEvent

    case_ids, promotion_ids = cleanup
    dev_id = projects[DEV_CODE]
    stamp = uuid.uuid4().hex[:8]
    dev_case_id, _lineage = await _create_case(
        dev_id, code=f"ARCH007-DEV-{stamp}", name="审批通知回投验证"
    )
    case_ids.add(dev_case_id)
    await _add_execution(dev_id, dev_case_id, status="PASS")

    promotions = await service.submit_promotion(
        dev_id, [dev_case_id], operator=operator, note="通知回投"
    )
    promotion = promotions[0]
    promotion_ids.add(promotion.id)
    from agent_eval.services.approvals import ApprovalService

    approved = await ApprovalService().approve(promotion.id, user=reviewer)
    assert approved["status"] == "APPROVED"

    event_id: int | None = None
    try:
        async with open_bypass_session() as db:
            event = (
                await db.execute(
                    select(NotificationEvent).where(
                        NotificationEvent.event_type == "approval.approved",
                        NotificationEvent.resource_id == str(promotion.id),
                    )
                )
            ).scalars().first()
            assert event is not None
            event_id = int(event.id)
            assert event.project_id == dev_id
            assert event.owner_user_id == operator.id
            delivery = (
                await db.execute(
                    select(NotificationDelivery).where(
                        NotificationDelivery.event_id == event.id,
                        NotificationDelivery.user_id == operator.id,
                        NotificationDelivery.delivery_kind == "INBOX",
                    )
                )
            ).scalars().first()
            assert delivery is not None
    finally:
        if event_id is not None:
            async with open_bypass_session() as db:
                await db.execute(
                    delete(NotificationDelivery).where(
                        NotificationDelivery.event_id == event_id
                    )
                )
                await db.execute(
                    delete(NotificationEvent).where(NotificationEvent.id == event_id)
                )
                await db.commit()


async def test_approval_post_case_flow_returns_gate_report_and_attached_trace(
    projects: dict[str, int],
    operator: CurrentUser,
    cleanup,
) -> None:
    """POST /approvals 创建 CASE_PROMOTION 应返回 gate_report 并透传 attached_trace_uid。"""
    case_ids, promotion_ids = cleanup
    dev_id = projects[DEV_CODE]
    stamp = uuid.uuid4().hex[:8]
    pass_case_id, _ = await _create_case(
        dev_id, code=f"CLOSURE-PASS-{stamp}", name="POST Approvals 通过门禁"
    )
    fail_case_id, _ = await _create_case(
        dev_id, code=f"CLOSURE-FAIL-{stamp}", name="POST Approvals 缺执行门禁失败"
    )
    case_ids.update({pass_case_id, fail_case_id})
    await _add_execution(dev_id, pass_case_id, status="PASS", trace_uid=f"trace-post-{stamp}")

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test/api/v1", timeout=60
        ) as client:
            login = await client.post(
                "/auth/login",
                json={"username": settings.admin_username, "password": settings.admin_password},
            )
            assert login.status_code == 200, login.text
            client.headers["Authorization"] = f"Bearer {login.json()['access_token']}"

            res_ok = await client.post(
                "/approvals",
                headers={"X-Project-Id": str(dev_id)},
                json={
                    "kind": "CASE_PROMOTION",
                    "case_ids": [pass_case_id],
                    "note": "附带调试轨迹提交",
                    "attached_trace_uid": f"trace-post-{stamp}",
                },
            )
            assert res_ok.status_code == 200, res_ok.text
            ok_created = res_ok.json()["created"][0]
            promotion_ids.add(ok_created["id"])
            assert ok_created["status"] == "PENDING"
            assert ok_created["direction"] == "DEV_TO_QA"
            assert ok_created["action_type"] == "CREATE"
            assert ok_created["source_case_id"] == pass_case_id
            assert ok_created["gate_report"] is not None
            assert ok_created["gate_report"]["passed"] is True
            assert len(ok_created["gate_report"]["gates"]) == 5

            detail_ok = await client.get(
                f"/approvals/{ok_created['id']}",
                headers={"X-Project-Id": str(dev_id)},
            )
            assert detail_ok.status_code == 200, detail_ok.text
            assert detail_ok.json()["detail_json"]["attached_trace_uid"] == f"trace-post-{stamp}"

            res_fail = await client.post(
                "/approvals",
                headers={"X-Project-Id": str(dev_id)},
                json={
                    "kind": "CASE_PROMOTION",
                    "case_ids": [fail_case_id],
                    "note": "无执行记录提交",
                },
            )
            assert res_fail.status_code == 200, res_fail.text
            fail_created = res_fail.json()["created"][0]
            promotion_ids.add(fail_created["id"])
            assert fail_created["status"] == "FAILED_PRECONDITION"
            assert fail_created["gate_report"]["passed"] is False


async def test_cross_stage_create_resets_local_fields_and_update_invalidates_review(
    projects: dict[str, int],
    operator: CurrentUser,
    reviewer: CurrentUser,
    cleanup,
) -> None:
    """CREATE 重置目标阶段本地字段；UPDATE 仅在契约/语义字段变更时使 APPROVED 评审失效。"""
    case_ids, promotion_ids = cleanup
    dev_id, qa_id = projects[DEV_CODE], projects[QA_CODE]
    stamp = uuid.uuid4().hex[:8]
    dev_case_id, _ = await _create_case(
        dev_id, code=f"CLOSURE-RST-{stamp}", name="阶段字段隔离验证"
    )
    high_dev_id, _ = await _create_case(
        dev_id, code=f"CLOSURE-HIGH-{stamp}", name="高风险 CREATE 待审"
    )
    case_ids.update({dev_case_id, high_dev_id})

    async with open_bypass_session() as db:
        low_case = await db.get(CaseModel, dev_case_id)
        assert low_case is not None
        low_case.risk_level = "LOW"
        low_case.review_status = "APPROVED"
        low_case.reviewed_by = "dev-reviewer"
        low_case.dataset_version = "dev-ds-v1"
        low_case.owner = "dev-owner"
        low_case.dedupe_hash = "dev-hash-1"

        high_case = await db.get(CaseModel, high_dev_id)
        assert high_case is not None
        high_case.risk_level = "HIGH"
        high_case.review_status = "APPROVED"
        high_case.reviewed_by = "dev-reviewer"
        high_case.dataset_version = "dev-ds-v2"
        high_case.owner = "dev-owner"
        high_case.dedupe_hash = "dev-hash-2"
        high_rev = (
            await db.execute(
                select(RevisionModel).where(RevisionModel.case_id == high_dev_id)
            )
        ).scalars().first()
        assert high_rev is not None
        high_rev.snapshot = build_snapshot(high_case)
        await db.commit()

    await _add_execution(dev_id, dev_case_id, status="PASS")
    await _add_execution(dev_id, high_dev_id, status="PASS")

    low_promos = await service.submit_promotion(dev_id, [dev_case_id], operator=operator)
    high_promos = await service.submit_promotion(dev_id, [high_dev_id], operator=operator)
    promotion_ids.update({low_promos[0].id, high_promos[0].id})

    low_approved = await service.approve_promotion(
        low_promos[0].id, project_id=qa_id, reviewer=reviewer
    )
    high_approved = await service.approve_promotion(
        high_promos[0].id, project_id=qa_id, reviewer=reviewer
    )
    qa_case_id = int(low_approved.target_case_id or 0)
    qa_high_id = int(high_approved.target_case_id or 0)
    case_ids.update({qa_case_id, qa_high_id})

    async with open_bypass_session() as db:
        qa_low = await db.get(CaseModel, qa_case_id)
        qa_high = await db.get(CaseModel, qa_high_id)
        assert qa_low is not None and qa_high is not None
        assert qa_low.status == "ACTIVE"
        assert qa_low.review_status == "NOT_REQUIRED"
        assert qa_low.reviewed_by is None
        assert qa_low.dataset_version is None
        assert qa_low.owner is None
        assert qa_low.dedupe_hash is None

        assert qa_high.status == "ACTIVE"
        assert qa_high.review_status == "PENDING"
        assert qa_high.reviewed_by is None
        assert qa_high.dataset_version is None

        # 模拟 QA 侧已评审 + 冻结 + 设黄金集
        qa_low.review_status = "APPROVED"
        qa_low.reviewed_by = "qa-reviewer"
        qa_low.dataset_version = "qa-frozen-v1"
        qa_low.case_tier = "QA_GOLDEN"
        await db.commit()

    # 1) 仅修改 name/tags（非评审失效字段），保留 APPROVED 与 dataset_version
    async with open_bypass_session() as db:
        dev_c = await db.get(CaseModel, dev_case_id)
        assert dev_c is not None
        dev_c.name = "仅改名称不改契约"
        dev_c.tags = ["phase4", "rename-only"]
        dev_c.current_version += 1
        await db.flush()
        db.add(
            RevisionModel(
                case_id=dev_c.id,
                project_id=dev_id,
                version=dev_c.current_version,
                change_type="UPDATE",
                operator="pytest-phase4",
                summary="仅改名",
                snapshot=build_snapshot(dev_c),
            )
        )
        await db.commit()
    await _add_execution(dev_id, dev_case_id, status="PASS", case_version=2)
    promo_meta = await service.submit_promotion(dev_id, [dev_case_id], operator=operator)
    promotion_ids.add(promo_meta[0].id)
    await service.approve_promotion(
        promo_meta[0].id, project_id=qa_id, reviewer=reviewer, preserve_golden=True
    )
    async with open_bypass_session() as db:
        qa_low = await db.get(CaseModel, qa_case_id)
        assert qa_low is not None
        assert qa_low.case_tier == "QA_GOLDEN"
        assert qa_low.review_status == "APPROVED"
        assert qa_low.reviewed_by == "qa-reviewer"
        assert qa_low.dataset_version == "qa-frozen-v1"

    # 2) 修改 query（语义字段）且 preserve_golden=True -> 保留 QA_GOLDEN 但重置评审并清冻结版本
    async with open_bypass_session() as db:
        dev_c = await db.get(CaseModel, dev_case_id)
        assert dev_c is not None
        dev_c.query = "变更后的核心用户问题？"
        dev_c.current_version += 1
        await db.flush()
        db.add(
            RevisionModel(
                case_id=dev_c.id,
                project_id=dev_id,
                version=dev_c.current_version,
                change_type="UPDATE",
                operator="pytest-phase4",
                summary="变更问题契约",
                snapshot=build_snapshot(dev_c),
            )
        )
        await db.commit()
    await _add_execution(dev_id, dev_case_id, status="PASS", case_version=3)
    promo_sem = await service.submit_promotion(dev_id, [dev_case_id], operator=operator)
    promotion_ids.add(promo_sem[0].id)
    await service.approve_promotion(
        promo_sem[0].id, project_id=qa_id, reviewer=reviewer, preserve_golden=True
    )
    async with open_bypass_session() as db:
        ap_sem = await db.get(CasePromotion, promo_sem[0].id)
        assert ap_sem is not None
        assert ap_sem.detail_json.get("review_invalidated") is True
        qa_low = await db.get(CaseModel, qa_case_id)
        assert qa_low is not None
        assert qa_low.case_tier == "QA_GOLDEN"
        assert qa_low.review_status == "PENDING"
        assert qa_low.reviewed_by is None
        assert qa_low.dataset_version is None


async def _drop_user(user_id: int) -> None:
    async with open_bypass_session() as db:
        await db.execute(delete(ProjectMember).where(ProjectMember.user_id == user_id))
        await db.execute(delete(SysUser).where(SysUser.id == user_id))
        await db.commit()


async def test_pending_map_diff_redaction_and_delete_stale(
    projects: dict[str, int],
    operator: CurrentUser,
    reviewer: CurrentUser,
    cleanup,
) -> None:
    """pending-map 含可操作在途且向同项目读成员可见；QA_GOLDEN 对纯 DEV 脱敏；软删用例置在途为 STALE。"""
    case_ids, promotion_ids = cleanup
    dev_id, qa_id = projects[DEV_CODE], projects[QA_CODE]
    stamp = uuid.uuid4().hex[:8]
    dev_reader_id, dev_reader = await _make_member_user(
        f"dev_reader_{stamp}", dev_id, "PROJECT_VIEWER"
    )
    dev_owner_id, dev_owner = await _make_member_user(
        f"dev_owner_{stamp}", dev_id, "PROJECT_OWNER"
    )
    dev_case_id, lineage = await _create_case(
        dev_id, code=f"CLOSURE-MAP-{stamp}", name="在途与脱敏测试"
    )
    qa_case_id, _ = await _create_case(
        qa_id,
        code=f"CLOSURE-MAP-QA-{stamp}",
        name="QA 黄金对标用例",
        lineage_key=lineage,
        case_tier="QA_GOLDEN",
    )
    case_ids.update({dev_case_id, qa_case_id})
    await _add_execution(dev_id, dev_case_id, status="PASS")

    try:
        promos = await service.submit_promotion(dev_id, [dev_case_id], operator=dev_owner)
        promo = promos[0]
        promotion_ids.add(promo.id)

        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test/api/v1", timeout=60
            ) as client:
                reader_login = await client.post(
                    "/auth/login",
                    json={"username": dev_reader.username, "password": "TransferPass123"},
                )
                assert reader_login.status_code == 200, reader_login.text
                reader_headers = {
                    "Authorization": f"Bearer {reader_login.json()['access_token']}",
                    "X-Project-Id": str(dev_id),
                }

                owner_login = await client.post(
                    "/auth/login",
                    json={"username": dev_owner.username, "password": "TransferPass123"},
                )
                assert owner_login.status_code == 200, owner_login.text
                owner_headers = {
                    "Authorization": f"Bearer {owner_login.json()['access_token']}",
                    "X-Project-Id": str(dev_id),
                }

                admin_login = await client.post(
                    "/auth/login",
                    json={"username": settings.admin_username, "password": settings.admin_password},
                )
                assert admin_login.status_code == 200
                admin_headers = {
                    "Authorization": f"Bearer {admin_login.json()['access_token']}",
                    "X-Project-Id": str(dev_id),
                }

                # 同项目读成员可见他人发起的在途审批（can_open=False）
                pm_res = await client.get(
                    "/approvals/pending-map",
                    headers=reader_headers,
                    params={
                        "resource_type": "test_case",
                        "resource_ids_csv": str(dev_case_id),
                        "include_actionable": "true",
                    },
                )
                assert pm_res.status_code == 200, pm_res.text
                items = pm_res.json().get("items", {})
                assert str(dev_case_id) in items
                assert items[str(dev_case_id)]["status"] == "PENDING"
                assert items[str(dev_case_id)]["requested_by_name"]
                assert items[str(dev_case_id)]["can_open"] is False

                # 纯 DEV 发起人查看 QA_GOLDEN 目标审批时字段级 diff 脱敏
                detail_dev = await client.get(
                    f"/approvals/{promo.id}",
                    headers=owner_headers,
                )
                assert detail_dev.status_code == 200, detail_dev.text
                d_dev = detail_dev.json()
                assert d_dev["target_case_tier"] == "QA_GOLDEN"
                assert d_dev["target_snapshot_redacted"] is True
                assert not d_dev["diff"]
                assert d_dev["has_diff"] is True

                # QA 管理员查看可见结构化字段 diff 与 preserve_golden 资格
                detail_qa = await client.get(
                    f"/approvals/{promo.id}",
                    headers={
                        "Authorization": admin_headers["Authorization"],
                        "X-Project-Id": str(qa_id),
                    },
                )
                assert detail_qa.status_code == 200, detail_qa.text
                d_qa = detail_qa.json()
                assert d_qa["target_snapshot_redacted"] is False
                assert d_qa["can_preserve_golden"] is True
                assert isinstance(d_qa["diff"], list) and len(d_qa["diff"]) > 0

                # 软删源端用例应自动将在途流转标记为 STALE
                del_res = await client.delete(
                    f"/cases/{dev_case_id}", headers=admin_headers
                )
                assert del_res.status_code == 200, del_res.text

        async with open_bypass_session() as db:
            row = await db.get(CasePromotion, promo.id)
            assert row is not None
            assert row.status == "STALE"
    finally:
        await _drop_user(dev_reader_id)
        await _drop_user(dev_owner_id)


async def test_candidate_lifecycle_reject_withdraw_and_resubmit(
    projects: dict[str, int],
    cleanup,
) -> None:
    """未转正坏例：门禁失败保持 NEW，驳回->REJECTED，撤回->NEW，退回修改->resubmit 刷新门禁。"""
    case_ids, promotion_ids = cleanup
    dev_id, qa_id = projects[DEV_CODE], projects[QA_CODE]
    stamp = uuid.uuid4().hex[:8]
    qa_owner_id, qa_owner = await _make_member_user(
        f"qa_cand_{stamp}", qa_id, "PROJECT_OWNER"
    )
    dev_owner_id, dev_owner = await _make_member_user(
        f"dev_cand_{stamp}", dev_id, "PROJECT_OWNER"
    )
    candidate_ids: set[int] = set()
    try:
        from agent_eval.services.approvals import ApprovalService

        # 1) DEV 已存在同名 code 触发 Gate 3 FAILED_PRECONDITION，坏例仍维持 NEW
        collide_dev_id, _ = await _create_case(
            dev_id, code=f"CAND-BAD-{stamp}", name="DEV 已存在同名坏例"
        )
        case_ids.add(collide_dev_id)
        async with open_bypass_session() as db:
            bad_cand = CaseCandidate(
                project_id=qa_id,
                source="TRACE",
                raw_question="冲突编号坏例",
                draft={"code": f"CAND-BAD-{stamp}", "name": "碰撞坏例"},
                status="NEW",
            )
            db.add(bad_cand)
            await db.flush()
            bad_cand_id = int(bad_cand.id)
            candidate_ids.add(bad_cand_id)

            good_cand = CaseCandidate(
                project_id=qa_id,
                source="TRACE",
                raw_question="为什么套餐资费扣费异常？",
                draft={
                    "code": f"CAND-GOOD-{stamp}",
                    "name": "坏例状态回收验证",
                    "case_type": "SINGLE",
                    "query": "为什么套餐资费扣费异常？",
                    "expected_answer": "应核对上月超套流量明细。",
                },
                status="NEW",
            )
            db.add(good_cand)
            await db.flush()
            good_cand_id = int(good_cand.id)
            candidate_ids.add(good_cand_id)
            await db.commit()

        failed_promo = await service.transfer_candidate_to_dev(
            bad_cand_id, operator=qa_owner, note="缺必填字段"
        )
        promotion_ids.add(failed_promo.id)
        assert failed_promo.status == "FAILED_PRECONDITION"
        async with open_bypass_session() as db:
            c_row = await db.get(CaseCandidate, bad_cand_id)
            assert c_row is not None and c_row.status == "NEW"

        # 2) 转交 -> 退回修改 -> 改 draft 重提 -> 撤回 -> 重提 -> 拒绝
        promo1 = await service.transfer_candidate_to_dev(
            good_cand_id, operator=qa_owner, note="首提"
        )
        promotion_ids.add(promo1.id)
        assert promo1.status == "PENDING"
        async with open_bypass_session() as db:
            c_row = await db.get(CaseCandidate, good_cand_id)
            assert c_row is not None and c_row.status == "TRIAGED"

        ap_svc = ApprovalService()
        await ap_svc.request_changes(promo1.id, user=dev_owner, comment="请补充期望口径")
        async with open_bypass_session() as db:
            c_row = await db.get(CaseCandidate, good_cand_id)
            assert c_row is not None
            c_row.draft = {**(c_row.draft or {}), "expected_answer": "补充后的清晰预期"}
            await db.commit()
        resubmitted = await ap_svc.resubmit(promo1.id, user=qa_owner, comment="已补充")
        assert resubmitted["status"] == "PENDING"

        await ap_svc.withdraw(promo1.id, user=qa_owner, comment="先撤回调整")
        async with open_bypass_session() as db:
            c_row = await db.get(CaseCandidate, good_cand_id)
            assert c_row is not None and c_row.status == "NEW"

        promo2 = await service.transfer_candidate_to_dev(
            good_cand_id, operator=qa_owner, note="二提"
        )
        promotion_ids.add(promo2.id)
        await ap_svc.reject(promo2.id, user=dev_owner, comment="属于重复工单")
        async with open_bypass_session() as db:
            c_row = await db.get(CaseCandidate, good_cand_id)
            assert c_row is not None and c_row.status == "REJECTED"
    finally:
        if candidate_ids:
            async with open_bypass_session() as db:
                await db.execute(
                    delete(CaseCandidate).where(CaseCandidate.id.in_(candidate_ids))
                )
                await db.commit()
        await _drop_user(qa_owner_id)
        await _drop_user(dev_owner_id)


async def test_status_gate_deleted_code_collision_and_ignore_reason(
    projects: dict[str, int],
    operator: CurrentUser,
    cleanup,
) -> None:
    """状态准入、Gate 4 软删编号碰撞提示与忽略上游原因审计。"""
    case_ids, promotion_ids = cleanup
    dev_id, qa_id = projects[DEV_CODE], projects[QA_CODE]
    stamp = uuid.uuid4().hex[:8]

    dev_draft_id, _ = await _create_case(dev_id, code=f"ST-DEV-{stamp}", name="DEV 草稿")
    qa_draft_id, _ = await _create_case(qa_id, code=f"ST-QA-{stamp}", name="QA 草稿")
    qa_disabled_id, _ = await _create_case(qa_id, code=f"ST-DIS-{stamp}", name="QA 停用")
    soft_del_qa_id, _ = await _create_case(qa_id, code=f"COLLIDE-{stamp}", name="QA 已删编号")
    dev_collide_id, _ = await _create_case(dev_id, code=f"COLLIDE-{stamp}", name="DEV 碰撞编号")
    case_ids.update({dev_draft_id, qa_draft_id, qa_disabled_id, soft_del_qa_id, dev_collide_id})

    async with open_bypass_session() as db:
        d1 = await db.get(CaseModel, dev_draft_id)
        d2 = await db.get(CaseModel, qa_draft_id)
        d3 = await db.get(CaseModel, qa_disabled_id)
        d4 = await db.get(CaseModel, soft_del_qa_id)
        assert d1 and d2 and d3 and d4
        d1.status = "DRAFT"
        d2.status = "DRAFT"
        d3.status = "DISABLED"
        d4.deleted_at = now()
        await db.commit()

    await _add_execution(dev_id, dev_draft_id, status="PASS")
    await _add_execution(dev_id, dev_collide_id, status="PASS")

    # DEV -> QA 仅允许 ACTIVE
    with pytest.raises(ValidationError):
        await service.submit_promotion(dev_id, [dev_draft_id], operator=operator)

    # QA -> DEV 允许 DRAFT、拒绝 DISABLED
    p_qa_draft = (await service.submit_promotion(qa_id, [qa_draft_id], operator=operator))[0]
    promotion_ids.add(p_qa_draft.id)
    assert p_qa_draft.status == "PENDING"
    with pytest.raises(ValidationError):
        await service.submit_promotion(qa_id, [qa_disabled_id], operator=operator)

    # Gate 4 命中目标空间软删 code 冲突
    p_collide = (await service.submit_promotion(dev_id, [dev_collide_id], operator=operator))[0]
    promotion_ids.add(p_collide.id)
    assert p_collide.status == "FAILED_PRECONDITION"
    g4 = next(g for g in p_collide.gate_report["gates"] if g["key"] == "LINEAGE_DEDUPE")
    assert g4["passed"] is False
    assert any("已删除" in issue for issue in g4["issues"])

    # ignore_upstream_version 记录忽略原因审计
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test/api/v1", timeout=60
        ) as client:
            login = await client.post(
                "/auth/login",
                json={"username": settings.admin_username, "password": settings.admin_password},
            )
            assert login.status_code == 200
            headers = {
                "Authorization": f"Bearer {login.json()['access_token']}",
                "X-Project-Id": str(dev_id),
            }
            # 构造伪上游关联
            async with open_bypass_session() as db:
                dc = await db.get(CaseModel, dev_collide_id)
                assert dc is not None
                dc.upstream_case_id = qa_draft_id
                dc.upstream_revision_version = 1
                await db.commit()
            ign = await client.post(
                f"/case-flow/cases/{dev_collide_id}/ignore-upstream",
                headers=headers,
                json={"reason": "保留本地测试口径"},
            )
            assert ign.status_code == 200, ign.text

    async with open_bypass_session() as db:
        logs = (
            await db.execute(
                select(SysAuditLog).where(
                    SysAuditLog.action == "case_upstream:ignored",
                    SysAuditLog.resource_id == str(dev_collide_id),
                )
            )
        ).scalars().all()
        assert logs and any(
            isinstance(entry.detail, dict) and entry.detail.get("reason") == "保留本地测试口径"
            for entry in logs
        )
