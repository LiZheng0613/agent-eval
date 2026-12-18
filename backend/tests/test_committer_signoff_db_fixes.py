"""Committer signoff DB/API 回归：dataset_version、Excel 清理、回滚与分诊写口径。"""

from __future__ import annotations

import hashlib
import importlib.util
import uuid
from collections.abc import AsyncIterator
from datetime import timedelta
from io import BytesIO
from pathlib import Path

import httpx
import pytest
from openpyxl import load_workbook
from sqlalchemy import delete, select

from agent_eval.core.config import settings
from agent_eval.core.context import CurrentUser
from agent_eval.core.event_bus import event_bus
from agent_eval.core.exceptions import NotFoundError
from agent_eval.core.permissions import ALL_PERMISSION_CODES
from agent_eval.db.base import now
from agent_eval.db.session import open_bypass_session
from agent_eval.main import app
from agent_eval.models.approval import ApprovalRequest
from agent_eval.models.candidate import CaseCandidate
from agent_eval.models.case_triage import CaseTriage, CaseTriageEvent
from agent_eval.models.environment import Environment
from agent_eval.models.execution import ExecutionRecord
from agent_eval.models.task import BatchTask
from agent_eval.models.test_case import TestCase, TestCaseRevision
from agent_eval.models.user import SysRole, SysUser, sys_user_role
from agent_eval.models.workspace import (
    DomainMember,
    Project,
    ProjectInvite,
    ProjectMember,
)
from agent_eval.schemas.triage import TriageBulkIn, TriageUpdateIn
from agent_eval.services.revision.snapshot import build_snapshot
from agent_eval.services.triage import service as triage_service

pytestmark = pytest.mark.asyncio

BASE = "http://test/api/v1"
DEV_CODE = "ask-bill-dev"


def _suffix() -> str:
    return uuid.uuid4().hex[:8]


async def _project_id(code: str = DEV_CODE) -> int:
    async with open_bypass_session() as db:
        pid = await db.scalar(select(Project.id).where(Project.code == code))
    assert pid is not None
    return int(pid)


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


async def _cleanup_triage_task(
    task_id: int | None,
    case_ids: list[int],
    *,
    env_ids: list[int] | None = None,
) -> None:
    async with open_bypass_session() as db:
        if task_id is not None:
            triage_ids = select(CaseTriage.id).where(CaseTriage.task_id == task_id)
            await db.execute(
                delete(CaseTriageEvent).where(CaseTriageEvent.triage_id.in_(triage_ids))
            )
            await db.execute(delete(CaseTriage).where(CaseTriage.task_id == task_id))
            await db.execute(
                delete(ExecutionRecord).where(ExecutionRecord.task_id == task_id)
            )
            await db.execute(delete(BatchTask).where(BatchTask.id == task_id))
        if case_ids:
            await db.execute(
                delete(TestCaseRevision).where(TestCaseRevision.case_id.in_(case_ids))
            )
            await db.execute(delete(TestCase).where(TestCase.id.in_(case_ids)))
        if env_ids:
            await db.execute(delete(Environment).where(Environment.id.in_(env_ids)))
        await db.commit()


@pytest.fixture(scope="module")
async def client() -> AsyncIterator[httpx.AsyncClient]:
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url=BASE, timeout=60
        ) as http:
            yield http


async def test_p1_05_create_and_import_non_approved_dataset_version_is_none(
    client: httpx.AsyncClient,
) -> None:
    project_id = await _project_id()
    headers = await _admin_headers(client, project_id)
    suffix = _suffix()
    case_ids: list[int] = []
    try:
        for status in ("PENDING", "REJECTED"):
            resp = await client.post(
                "/cases",
                headers=headers,
                json={
                    "code": f"SIGNOFF-P105-{status}-{suffix}",
                    "name": f"创建 {status} 用例",
                    "case_type": "SINGLE",
                    "query": "问题",
                    "review_status": status,
                },
            )
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert body["review_status"] == status
            assert body["dataset_version"] is None
            case_id = int(body["id"])
            case_ids.append(case_id)
            async with open_bypass_session() as db:
                row = await db.get(TestCase, case_id)
                assert row is not None
                assert row.dataset_version is None
                revision = (
                    await db.execute(
                        select(TestCaseRevision)
                        .where(TestCaseRevision.case_id == case_id)
                        .order_by(TestCaseRevision.version.desc())
                        .limit(1)
                    )
                ).scalar_one()
                assert revision.snapshot.get("dataset_version") is None

        from openpyxl import Workbook

        wb = Workbook()
        ws = wb.active
        ws.append(
            [
                "用例编号",
                "用例名称",
                "用例类型(SINGLE/STATIC_MULTI/DYNAMIC_MULTI)",
                "固定输入",
                "审核状态",
            ]
        )
        ws.append(
            [
                f"SIGNOFF-P105-IMP-{suffix}",
                "导入 PENDING 用例",
                "SINGLE",
                "导入问题",
                "PENDING",
            ]
        )
        buf = BytesIO()
        wb.save(buf)
        wb.close()
        resp = await client.post(
            "/cases/import",
            headers=headers,
            params={"dry_run": "false", "on_conflict": "error"},
            files={
                "file": (
                    "cases.xlsx",
                    buf.getvalue(),
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            },
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["failed"] == 0, resp.text
        async with open_bypass_session() as db:
            imported = (
                await db.execute(
                    select(TestCase).where(
                        TestCase.code == f"SIGNOFF-P105-IMP-{suffix}"
                    )
                )
            ).scalar_one()
            case_ids.append(int(imported.id))
            assert imported.review_status == "PENDING"
            assert imported.dataset_version is None
    finally:
        async with open_bypass_session() as db:
            if case_ids:
                await db.execute(
                    delete(TestCaseRevision).where(
                        TestCaseRevision.case_id.in_(case_ids)
                    )
                )
                await db.execute(delete(TestCase).where(TestCase.id.in_(case_ids)))
            await db.commit()


async def test_p2_01_approved_to_not_required_clears_frozen_dataset_version(
    client: httpx.AsyncClient,
) -> None:
    project_id = await _project_id()
    headers = await _admin_headers(client, project_id)
    suffix = _suffix()
    case_id: int | None = None
    try:
        resp = await client.post(
            "/cases",
            headers=headers,
            json={
                "code": f"SIGNOFF-P201-{suffix}",
                "name": "P2-01 用例",
                "case_type": "SINGLE",
                "query": "问题",
                "review_status": "APPROVED",
                "dataset_version": "frozen-v9",
            },
        )
        assert resp.status_code == 200, resp.text
        case_id = int(resp.json()["id"])
        patched = await client.put(
            f"/cases/{case_id}",
            headers=headers,
            json={"review_status": "NOT_REQUIRED", "query": "问题 v2"},
        )
        assert patched.status_code == 200, patched.text
        body = patched.json()
        assert body["review_status"] == "NOT_REQUIRED"
        assert body["dataset_version"] is None

        # 原本即 NOT_REQUIRED 的普通编辑保持默认 v1 语义
        resp2 = await client.post(
            "/cases",
            headers=headers,
            json={
                "code": f"SIGNOFF-P201-NR-{suffix}",
                "name": "保留 v1 用例",
                "case_type": "SINGLE",
                "query": "问题",
            },
        )
        assert resp2.status_code == 200, resp2.text
        other_id = int(resp2.json()["id"])
        assert resp2.json()["dataset_version"] == "v1"
        edited = await client.put(
            f"/cases/{other_id}", headers=headers, json={"description": "普通编辑"}
        )
        assert edited.status_code == 200, edited.text
        assert edited.json()["dataset_version"] == "v1"
        async with open_bypass_session() as db:
            await db.execute(
                delete(TestCaseRevision).where(TestCaseRevision.case_id == other_id)
            )
            await db.execute(delete(TestCase).where(TestCase.id == other_id))
            await db.commit()
    finally:
        if case_id is not None:
            async with open_bypass_session() as db:
                await db.execute(
                    delete(TestCaseRevision).where(
                        TestCaseRevision.case_id == case_id
                    )
                )
                await db.execute(delete(TestCase).where(TestCase.id == case_id))
                await db.commit()


async def test_p2_02_rollback_high_risk_promotes_pending_and_clears_version(
    client: httpx.AsyncClient,
) -> None:
    project_id = await _project_id()
    headers = await _admin_headers(client, project_id)
    suffix = _suffix()
    case_id: int | None = None
    try:
        resp = await client.post(
            "/cases",
            headers=headers,
            json={
                "code": f"SIGNOFF-P202-{suffix}",
                "name": "P2-02 回滚用例",
                "case_type": "SINGLE",
                "query": "v2",
                "risk_level": "LOW",
            },
        )
        assert resp.status_code == 200, resp.text
        case_id = int(resp.json()["id"])
        async with open_bypass_session() as db:
            case = await db.get(TestCase, case_id)
            assert case is not None
            high_snapshot = build_snapshot(case)
            high_snapshot["risk_level"] = "HIGH"
            high_snapshot["review_status"] = "PENDING"
            high_snapshot["query"] = "v1"
            revision = (
                await db.execute(
                    select(TestCaseRevision).where(
                        TestCaseRevision.case_id == case_id,
                        TestCaseRevision.version == 1,
                    )
                )
            ).scalar_one()
            revision.snapshot = high_snapshot
            revision.summary = "HIGH v1"
            case.current_version = 2
            case.dataset_version = "v1"
            await db.commit()
        rolled = await client.post(
            f"/cases/{case_id}/rollback", headers=headers, json={"version": 1}
        )
        assert rolled.status_code == 200, rolled.text
        body = rolled.json()
        assert body["risk_level"] == "HIGH"
        assert body["review_status"] == "PENDING"
        assert body["dataset_version"] is None
    finally:
        if case_id is not None:
            async with open_bypass_session() as db:
                await db.execute(
                    delete(TestCaseRevision).where(
                        TestCaseRevision.case_id == case_id
                    )
                )
                await db.execute(delete(TestCase).where(TestCase.id == case_id))
                await db.commit()


async def test_p2_03_excel_blank_cell_clears_soft_deleted_custom_field(
    client: httpx.AsyncClient,
) -> None:
    project_id = await _project_id()
    headers = await _admin_headers(client, project_id)
    suffix = _suffix()
    key = f"signoff_{suffix}"
    label = f"归档字段 {suffix}"
    field_id: int | None = None
    case_id: int | None = None
    try:
        created_field = await client.post(
            "/cases/fields",
            headers=headers,
            json={"key": key, "label": label, "field_type": "TEXT"},
        )
        assert created_field.status_code in {200, 201}, created_field.text
        field_id = int(created_field.json()["id"])
        created_case = await client.post(
            "/cases",
            headers=headers,
            json={
                "code": f"SIGNOFF-P203-{suffix}",
                "name": "P2-03 用例",
                "case_type": "SINGLE",
                "query": "问题",
                "custom_fields": {key: "归档值"},
            },
        )
        assert created_case.status_code == 200, created_case.text
        case_id = int(created_case.json()["id"])
        deleted = await client.delete(
            f"/cases/fields/{field_id}", headers=headers
        )
        assert deleted.status_code == 200, deleted.text
        exported = await client.get(
            "/cases/export", headers=headers, params={"ids": case_id}
        )
        assert exported.status_code == 200, exported.text
        wb = load_workbook(BytesIO(exported.content))
        try:
            ws = wb.active
            sheet_headers = [cell.value for cell in ws[1]]
            col = sheet_headers.index(f"{label}（已停用）") + 1
            ws.cell(row=2, column=col).value = None
            out = BytesIO()
            wb.save(out)
        finally:
            wb.close()
        imported = await client.post(
            "/cases/import",
            headers=headers,
            params={"dry_run": "false", "on_conflict": "upsert"},
            files={
                "file": (
                    "cases.xlsx",
                    out.getvalue(),
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            },
        )
        assert imported.status_code == 200, imported.text
        assert imported.json()["failed"] == 0, imported.text
        async with open_bypass_session() as db:
            row = await db.get(TestCase, case_id)
            assert row is not None
            assert key not in (row.custom_fields or {})
    finally:
        async with open_bypass_session() as db:
            if case_id is not None:
                await db.execute(
                    delete(TestCaseRevision).where(
                        TestCaseRevision.case_id == case_id
                    )
                )
                await db.execute(delete(TestCase).where(TestCase.id == case_id))
            if field_id is not None:
                from agent_eval.models.case_workbench import CaseFieldDefinition

                await db.execute(
                    delete(CaseFieldDefinition).where(
                        CaseFieldDefinition.id == field_id
                    )
                )
            await db.commit()


async def test_p1_04_domain_membership_does_not_complete_project_access_approvals() -> None:
    from agent_eval.services.workspaces.onboarding import (
        complete_pending_access_approvals,
    )

    suffix = _suffix()
    user_id: int | None = None
    domain_id: int | None = None
    approval_ids: list[int] = []
    try:
        async with open_bypass_session() as db:
            project = (
                await db.execute(select(Project).where(Project.code == DEV_CODE))
            ).scalar_one()
            domain_id = int(project.domain_id)
            user = SysUser(
                username=f"signoff_p104_{suffix}",
                username_lower=f"signoff_p104_{suffix}",
                display_name="P1-04 user",
                password_hash="hash",
                status="ACTIVE",
                must_change_password=False,
                token_version=1,
            )
            db.add(user)
            await db.flush()
            user_id = int(user.id)
            project_join = ApprovalRequest(
                kind="JOIN_PROJECT",
                category="ACCESS",
                status="PENDING",
                target_scope="PROJECT",
                target_domain_id=int(project.domain_id),
                target_project_id=int(project.id),
                resource_type="project_member",
                title=f"P1-04 join project {suffix}",
                requested_by_id=user_id,
                requested_by_name=user.username,
            )
            domain_join = ApprovalRequest(
                kind="JOIN_DOMAIN",
                category="ACCESS",
                status="PENDING",
                target_scope="DOMAIN",
                target_domain_id=int(project.domain_id),
                resource_type="domain_member",
                title=f"P1-04 join domain {suffix}",
                requested_by_id=user_id,
                requested_by_name=user.username,
            )
            db.add_all([project_join, domain_join])
            await db.flush()
            approval_ids = [int(project_join.id), int(domain_join.id)]
            await db.commit()

        reviewer = CurrentUser(
            id=1,
            username="admin",
            display_name="Admin",
            roles=frozenset({"SYSTEM_ADMIN"}),
            permissions=frozenset(ALL_PERMISSION_CODES),
            is_admin=True,
        )
        assert domain_id is not None and user_id is not None
        async with open_bypass_session() as db:
            closed_domain = await complete_pending_access_approvals(
                db,
                domain_id=domain_id,
                user_id=user_id,
                reviewer=reviewer,
            )
            await db.commit()
            closed_ids = {int(row.id) for row in closed_domain}
            assert set(approval_ids[1:]) == closed_ids
            project_row = await db.get(ApprovalRequest, approval_ids[0])
            assert project_row is not None
            assert project_row.status == "PENDING"
    finally:
        async with open_bypass_session() as db:
            if approval_ids:
                await db.execute(
                    delete(ApprovalRequest).where(ApprovalRequest.id.in_(approval_ids))
                )
            if user_id is not None:
                await db.execute(delete(SysUser).where(SysUser.id == user_id))
            await db.commit()


async def test_p1_03_stale_failure_covered_by_pass_cannot_be_patched_or_bulk_updated() -> None:
    project_id = await _project_id()
    suffix = _suffix()
    case_id: int | None = None
    task_id: int | None = None
    try:
        async with open_bypass_session() as db:
            case = TestCase(
                project_id=project_id,
                code=f"SIGNOFF-P103-{suffix}",
                name="P1-03 用例",
                case_type="SINGLE",
                query="q",
                lineage_key=uuid.uuid4().hex,
            )
            db.add(case)
            await db.flush()
            case_id = int(case.id)
            task = BatchTask(
                project_id=project_id,
                code=f"SIGNOFF-P103-T-{suffix}",
                name="P1-03 task",
                status="FAILED",
                case_ids=[case_id],
                total_cases=1,
            )
            db.add(task)
            await db.flush()
            task_id = int(task.id)
            base = now()
            fail_exec = ExecutionRecord(
                project_id=project_id,
                trace_uid=f"trace-p103-{suffix}-fail",
                task_id=task_id,
                case_id=case_id,
                case_version=1,
                environment_id=None,
                source="BATCH",
                status="FAIL",
                pass_flag=False,
                total_score=50.0,
                error_kind="ENV",
                error_message="old fail",
                started_at=base,
                finished_at=base,
            )
            db.add(fail_exec)
            await db.flush()
            fail_id = int(fail_exec.id)
            pass_exec = ExecutionRecord(
                project_id=project_id,
                trace_uid=f"trace-p103-{suffix}-pass",
                task_id=task_id,
                case_id=case_id,
                case_version=1,
                environment_id=None,
                source="BATCH",
                status="PASS",
                pass_flag=True,
                total_score=100.0,
                started_at=base,
                finished_at=base,
            )
            db.add(pass_exec)
            await db.flush()
            # 历史上已物化的陈旧失败处理行
            db.add(
                CaseTriage(
                    project_id=project_id,
                    task_id=task_id,
                    execution_id=fail_id,
                    case_id=case_id,
                    case_owner=None,
                    stage="UNASSIGNED",
                    priority="P2",
                    version=1,
                )
            )
            await db.commit()

        user = CurrentUser(
            id=1,
            username="admin",
            display_name="Admin",
            roles=frozenset({"SYSTEM_ADMIN"}),
            permissions=frozenset(ALL_PERMISSION_CODES),
            is_admin=True,
        )
        async with open_bypass_session() as db:
            task_row = await db.get(BatchTask, task_id)
            assert task_row is not None
            with pytest.raises(NotFoundError, match="处理记录不存在"):
                await triage_service.update_triage(
                    db,
                    task_row,
                    fail_id,
                    TriageUpdateIn(stage="IN_PROGRESS", version=1),
                    user,
                )
            bulk = await triage_service.bulk_triage(
                db,
                task_row,
                TriageBulkIn(execution_ids=[fail_id], action="progress"),
                user,
            )
            assert bulk.updated == 0
            assert bulk.skipped == 1
    finally:
        async with open_bypass_session() as db:
            if task_id is not None:
                triage_ids = select(CaseTriage.id).where(CaseTriage.task_id == task_id)
                await db.execute(
                    delete(CaseTriageEvent).where(
                        CaseTriageEvent.triage_id.in_(triage_ids)
                    )
                )
                await db.execute(delete(CaseTriage).where(CaseTriage.task_id == task_id))
                await db.execute(
                    delete(ExecutionRecord).where(ExecutionRecord.task_id == task_id)
                )
                await db.execute(delete(BatchTask).where(BatchTask.id == task_id))
            if case_id is not None:
                await db.execute(delete(TestCase).where(TestCase.id == case_id))
            await db.commit()


# --------------------------------------------------------------------------- #
# R-02：跨环境陈旧失败不可写/不计入 BALANCE；显式环境作用域可写
# --------------------------------------------------------------------------- #
async def test_r02_cross_environment_stale_failure_rejected_and_env_scope_allowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _noop(*_args, **_kwargs) -> None:
        return None

    monkeypatch.setattr(event_bus, "publish", _noop)
    monkeypatch.setattr(event_bus, "publish_execution", _noop)

    async def _fake_members(_db, _project_id: int) -> dict[str, dict]:
        return {
            "alice": {"display_name": "Alice", "role_code": "PROJECT_OWNER", "role_name": "Owner"},
            "bob": {"display_name": "Bob", "role_code": "PROJECT_OWNER", "role_name": "Owner"},
        }

    monkeypatch.setattr(triage_service, "_active_members", _fake_members)

    project_id = await _project_id()
    suffix = _suffix()
    task_id: int | None = None
    case_ids: list[int] = []
    env_ids: list[int] = []
    try:
        async with open_bypass_session() as db:
            env_a = Environment(
                project_id=project_id,
                code=f"R02-A-{suffix}",
                name="R02 env A",
                base_url="http://127.0.0.1:8002",
                visibility="PERSONAL",
            )
            env_b = Environment(
                project_id=project_id,
                code=f"R02-B-{suffix}",
                name="R02 env B",
                base_url="http://127.0.0.1:8003",
                visibility="PERSONAL",
            )
            db.add_all([env_a, env_b])
            await db.flush()
            env_a_id, env_b_id = int(env_a.id), int(env_b.id)
            env_ids = [env_a_id, env_b_id]

            cases = [
                TestCase(
                    project_id=project_id,
                    code=f"R02-{suffix}-{idx}",
                    name=f"R02 case {idx}",
                    case_type="SINGLE",
                    query="q",
                    lineage_key=uuid.uuid4().hex,
                )
                for idx in (1, 2)
            ]
            db.add_all(cases)
            await db.flush()
            case_ids = [int(row.id) for row in cases]
            task = BatchTask(
                project_id=project_id,
                code=f"R02-T-{suffix}",
                name="R02 cross-env task",
                status="FAILED",
                case_ids=case_ids,
                total_cases=2,
            )
            db.add(task)
            await db.flush()
            task_id = int(task.id)

            base = now()
            fail_a = ExecutionRecord(
                project_id=project_id,
                trace_uid=f"trace-r02-{suffix}-env-a-fail",
                task_id=task_id,
                case_id=case_ids[0],
                case_version=1,
                environment_id=env_a_id,
                source="BATCH",
                status="FAIL",
                pass_flag=False,
                total_score=50.0,
                error_kind="ENV",
                error_message="env A old fail",
                started_at=base - timedelta(hours=2),
                finished_at=base - timedelta(hours=2),
            )
            db.add(fail_a)
            await db.flush()
            fail_a_id = int(fail_a.id)

            pass_b = ExecutionRecord(
                project_id=project_id,
                trace_uid=f"trace-r02-{suffix}-env-b-pass",
                task_id=task_id,
                case_id=case_ids[0],
                case_version=1,
                environment_id=env_b_id,
                source="BATCH",
                status="PASS",
                pass_flag=True,
                total_score=100.0,
                started_at=base - timedelta(hours=1),
                finished_at=base - timedelta(hours=1),
            )
            db.add(pass_b)
            await db.flush()

            target_exec = ExecutionRecord(
                project_id=project_id,
                trace_uid=f"trace-r02-{suffix}-target",
                task_id=task_id,
                case_id=case_ids[1],
                case_version=1,
                environment_id=None,
                source="BATCH",
                status="FAIL",
                pass_flag=False,
                total_score=40.0,
                error_kind="BUSINESS",
                error_message="target fail",
                started_at=base - timedelta(minutes=30),
                finished_at=base - timedelta(minutes=30),
            )
            db.add(target_exec)
            await db.flush()
            target_exec_id = int(target_exec.id)

            # 模拟历史已物化的 envA 陈旧失败处理行，并挂在 alice 名下。
            db.add(
                CaseTriage(
                    project_id=project_id,
                    task_id=task_id,
                    execution_id=fail_a_id,
                    case_id=case_ids[0],
                    case_owner=None,
                    stage="IN_PROGRESS",
                    assignee="alice",
                    priority="P2",
                    version=1,
                )
            )
            await db.commit()

        user = CurrentUser(
            id=1,
            username="admin",
            display_name="Admin",
            roles=frozenset({"SYSTEM_ADMIN"}),
            permissions=frozenset(ALL_PERMISSION_CODES),
            is_admin=True,
        )
        async with open_bypass_session() as db:
            task = await db.get(BatchTask, task_id)
            assert task is not None

            # 默认无环境作用域按每用例全局最新终态（Env B #2 PASS），陈旧 envA #1 不可写。
            with pytest.raises(NotFoundError, match="处理记录不存在"):
                await triage_service.update_triage(
                    db,
                    task,
                    fail_a_id,
                    TriageUpdateIn(stage="IN_PROGRESS", version=1),
                    user,
                )
            stale_bulk = await triage_service.bulk_triage(
                db,
                task,
                TriageBulkIn(execution_ids=[fail_a_id], action="progress"),
                user,
            )
            assert stale_bulk.updated == 0
            assert stale_bulk.skipped == 1

            # BALANCE 不应计入陈旧失败（alice 负载应为 0，而不是 1）。
            balance = await triage_service.bulk_triage(
                db,
                task,
                TriageBulkIn(
                    execution_ids=[target_exec_id],
                    action="assign",
                    strategy="BALANCE",
                ),
                user,
            )
            assert balance.updated == 1
            assert balance.skipped == 0
            target_row = (
                await db.execute(
                    select(CaseTriage).where(
                        CaseTriage.execution_id == target_exec_id
                    )
                )
            ).scalar_one()
            assert target_row.assignee == "alice", (
                "默认 BALANCE 不得计入被跨环境后续 PASS 覆盖的陈旧失败负载"
            )

            # 显式 environment_id=Env A 时其作用域最新失败就是 #1，允许 PATCH / bulk。
            updated = await triage_service.update_triage(
                db,
                task,
                fail_a_id,
                TriageUpdateIn(
                    stage="PENDING_VERIFY",
                    environment_id=env_a_id,
                    version=1,
                ),
                user,
            )
            assert int(updated.execution.id) == fail_a_id
            assert updated.triage.stage == "PENDING_VERIFY"

            env_bulk = await triage_service.bulk_triage(
                db,
                task,
                TriageBulkIn(
                    execution_ids=[fail_a_id],
                    action="progress",
                    environment_id=env_a_id,
                ),
                user,
            )
            assert env_bulk.updated == 1
            assert env_bulk.skipped == 0

            # environment_id=0 表示未绑定（UNBOUND）作用域。
            unbound_bulk = await triage_service.bulk_triage(
                db,
                task,
                TriageBulkIn(
                    execution_ids=[target_exec_id],
                    action="verify",
                    environment_id=0,
                ),
                user,
            )
            assert unbound_bulk.updated == 1
            assert unbound_bulk.skipped == 0
    finally:
        await _cleanup_triage_task(task_id, case_ids, env_ids=env_ids)


# --------------------------------------------------------------------------- #
# R-02：时间窗下钻展示的最新失败需同口径 range/since/until 才可写
# --------------------------------------------------------------------------- #
async def test_r02_time_window_failure_write_requires_same_range_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _noop(*_args, **_kwargs) -> None:
        return None

    monkeypatch.setattr(event_bus, "publish", _noop)
    monkeypatch.setattr(event_bus, "publish_execution", _noop)

    project_id = await _project_id()
    suffix = _suffix()
    task_id: int | None = None
    case_ids: list[int] = []
    try:
        async with open_bypass_session() as db:
            case = TestCase(
                project_id=project_id,
                code=f"R02-WIN-{suffix}",
                name="R02 time window case",
                case_type="SINGLE",
                query="q",
                lineage_key=uuid.uuid4().hex,
            )
            db.add(case)
            await db.flush()
            case_ids = [int(case.id)]
            task = BatchTask(
                project_id=project_id,
                code=f"R02-WIN-T-{suffix}",
                name="R02 time window task",
                status="FAILED",
                case_ids=case_ids,
                total_cases=1,
            )
            db.add(task)
            await db.flush()
            task_id = int(task.id)
            base = now()
            fail_exec = ExecutionRecord(
                project_id=project_id,
                trace_uid=f"trace-r02-win-{suffix}-fail",
                task_id=task_id,
                case_id=case_ids[0],
                case_version=1,
                environment_id=None,
                source="BATCH",
                status="FAIL",
                pass_flag=False,
                total_score=50.0,
                error_kind="ENV",
                error_message="fail in 24h",
                started_at=base - timedelta(hours=2),
                finished_at=base - timedelta(hours=2),
            )
            db.add(fail_exec)
            await db.flush()
            fail_exec_id = int(fail_exec.id)
            pass_exec = ExecutionRecord(
                project_id=project_id,
                trace_uid=f"trace-r02-win-{suffix}-pass",
                task_id=task_id,
                case_id=case_ids[0],
                case_version=1,
                environment_id=None,
                source="BATCH",
                status="PASS",
                pass_flag=True,
                total_score=100.0,
                started_at=base - timedelta(hours=1),
                finished_at=base - timedelta(hours=1),
            )
            db.add(pass_exec)
            await db.commit()

        user = CurrentUser(
            id=1,
            username="admin",
            display_name="Admin",
            roles=frozenset({"SYSTEM_ADMIN"}),
            permissions=frozenset(ALL_PERMISSION_CODES),
            is_admin=True,
        )
        async with open_bypass_session() as db:
            task = await db.get(BatchTask, task_id)
            assert task is not None

            # 时间窗下钻读路径展示窗口内最新失败 #1。
            items, total = await triage_service.triage_items(
                db,
                task,
                range_key="24h",
                scope="actionable",
                allow_write=True,
            )
            assert total == 1
            assert {int(item.execution.id) for item in items} == {fail_exec_id}
            version = items[0].triage.version

            # 不带时间窗写路径看到的是全局最新终态 PASS，因此拒绝 #1。
            with pytest.raises(NotFoundError, match="处理记录不存在"):
                await triage_service.update_triage(
                    db,
                    task,
                    fail_exec_id,
                    TriageUpdateIn(stage="IN_PROGRESS", version=version),
                    user,
                )
            stale_bulk = await triage_service.bulk_triage(
                db,
                task,
                TriageBulkIn(execution_ids=[fail_exec_id], action="progress"),
                user,
            )
            assert stale_bulk.updated == 0
            assert stale_bulk.skipped == 1

            # 前端透传 range="24h"（JSON alias）后 PATCH / bulk 与读路径命中同一项。
            range_payload = TriageUpdateIn.model_validate(
                {"stage": "PENDING_VERIFY", "range": "24h", "version": version}
            )
            assert range_payload.range_key == "24h"
            updated = await triage_service.update_triage(
                db, task, fail_exec_id, range_payload, user
            )
            assert updated.triage.stage == "PENDING_VERIFY"

            range_bulk_in = TriageBulkIn.model_validate(
                {
                    "execution_ids": [fail_exec_id],
                    "action": "progress",
                    "range": "24h",
                }
            )
            assert range_bulk_in.range_key == "24h"
            range_bulk = await triage_service.bulk_triage(
                db, task, range_bulk_in, user
            )
            assert range_bulk.updated == 1
            assert range_bulk.skipped == 0

            # 显式 since/until 与 range 同口径，支持继续关闭窗口内最新失败。
            row = (
                await db.execute(
                    select(CaseTriage).where(
                        CaseTriage.execution_id == fail_exec_id
                    )
                )
            ).scalar_one()
            closed = await triage_service.update_triage(
                db,
                task,
                fail_exec_id,
                TriageUpdateIn(
                    stage="DONE",
                    issue_type="SYSTEM",
                    version=row.version,
                    since=base - timedelta(hours=3),
                    until=base,
                ),
                user,
            )
            assert closed.triage.stage == "DONE"
    finally:
        await _cleanup_triage_task(task_id, case_ids)


# --------------------------------------------------------------------------- #
# R-03：候选转正创建 PENDING/REJECTED 用例清空 dataset_version 与修订快照
# --------------------------------------------------------------------------- #
async def test_r03_promote_candidate_clears_dataset_version_for_pending_and_rejected(
    client: httpx.AsyncClient,
) -> None:
    project_id = await _project_id()
    headers = await _admin_headers(client, project_id)
    suffix = _suffix()
    candidate_ids: list[int] = []
    case_ids: list[int] = []
    try:
        for status in ("PENDING", "REJECTED"):
            created = await client.post(
                "/candidates",
                headers=headers,
                json={
                    "source": "MANUAL",
                    "raw_question": f"R03 候选问题 {status} {suffix}",
                },
            )
            assert created.status_code == 200, created.text
            candidate_id = int(created.json()["id"])
            candidate_ids.append(candidate_id)
            promoted = await client.post(
                f"/candidates/{candidate_id}/promote",
                headers=headers,
                json={
                    "case": {
                        "code": f"SIGNOFF-R03-{status}-{suffix}",
                        "name": f"R03 {status} 候选转正",
                        "case_type": "SINGLE",
                        "query": "候选转正查询",
                        "review_status": status,
                    }
                },
            )
            assert promoted.status_code == 200, promoted.text
            case_id = int(promoted.json()["case_id"])
            case_ids.append(case_id)
            async with open_bypass_session() as db:
                row = await db.get(TestCase, case_id)
                assert row is not None
                assert row.review_status == status
                assert row.dataset_version is None
                revision = (
                    await db.execute(
                        select(TestCaseRevision)
                        .where(TestCaseRevision.case_id == case_id)
                        .order_by(TestCaseRevision.version.desc())
                        .limit(1)
                    )
                ).scalar_one()
                assert revision.snapshot.get("dataset_version") is None
    finally:
        async with open_bypass_session() as db:
            if candidate_ids:
                await db.execute(
                    delete(CaseCandidate).where(CaseCandidate.id.in_(candidate_ids))
                )
            if case_ids:
                await db.execute(
                    delete(TestCaseRevision).where(
                        TestCaseRevision.case_id.in_(case_ids)
                    )
                )
                await db.execute(delete(TestCase).where(TestCase.id.in_(case_ids)))
            await db.commit()


# --------------------------------------------------------------------------- #
# R-04：E2E 清理统一分支删除临时角色引用后再删 sys_role（FK RESTRICT）
# --------------------------------------------------------------------------- #
def _load_cleanup_e2e_module():
    path = (
        Path(__file__).resolve().parents[2]
        / "frontend"
        / "e2e"
        / "helpers"
        / "cleanup_e2e_mt.py"
    )
    spec = importlib.util.spec_from_file_location("cleanup_e2e_mt_r04", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_r04_cleanup_unified_branch_removes_temp_role_references() -> None:
    project_id = await _project_id()
    suffix = _suffix()
    run_id = f"r04{suffix}"
    temp_role_id: int | None = None
    temp_user_id: int | None = None
    demo_user_id: int | None = None
    invite_id: int | None = None
    try:
        async with open_bypass_session() as db:
            project = (
                await db.execute(select(Project).where(Project.id == project_id))
            ).scalar_one()
            domain_id = int(project.domain_id)

            temp_role = SysRole(
                code=f"E2E_MT_{run_id.upper()}_X",
                name=f"R04 temp role {suffix}",
                scope="PROJECT",
            )
            temp_user = SysUser(
                username=f"e2e_mt_{run_id}_tmp",
                username_lower=f"e2e_mt_{run_id}_tmp",
                display_name="R04 temp user",
                password_hash="hash",
                status="ACTIVE",
                must_change_password=False,
                token_version=1,
            )
            # 已有 demo 成员（不匹配清理前缀），用于验证按 role_id 清除引用。
            demo_user = SysUser(
                username=f"r04demo_{suffix}",
                username_lower=f"r04demo_{suffix}",
                display_name="R04 demo member",
                password_hash="hash",
                status="ACTIVE",
                must_change_password=False,
                token_version=1,
            )
            db.add_all([temp_role, temp_user, demo_user])
            await db.flush()
            temp_role_id = int(temp_role.id)
            temp_user_id = int(temp_user.id)
            demo_user_id = int(demo_user.id)

            db.add(
                ProjectMember(
                    project_id=project_id,
                    user_id=demo_user_id,
                    role_id=temp_role_id,
                )
            )
            db.add(
                DomainMember(
                    domain_id=domain_id,
                    user_id=demo_user_id,
                    role_id=temp_role_id,
                )
            )
            await db.execute(
                sys_user_role.insert().values(
                    user_id=demo_user_id,
                    role_id=temp_role_id,
                )
            )
            invite = ProjectInvite(
                target_type="PROJECT",
                project_id=project_id,
                role_id=temp_role_id,
                label=f"e2e_mt_{run_id}_invite",
                code_prefix=f"R04{suffix}"[:16],
                code_hash=hashlib.sha256(
                    f"r04-{run_id}-{suffix}".encode()
                ).hexdigest(),
                max_uses=1,
                used_count=0,
                created_by=demo_user_id,
            )
            db.add(invite)
            await db.flush()
            invite_id = int(invite.id)
            await db.commit()

        cleanup_module = _load_cleanup_e2e_module()
        result = await cleanup_module._cleanup(run_id)
        assert result["run_id"] == run_id

        async with open_bypass_session() as db:
            assert (
                await db.scalar(select(SysRole.id).where(SysRole.id == temp_role_id))
            ) is None
            assert (
                await db.scalar(
                    select(SysUser.id).where(SysUser.id == temp_user_id)
                )
            ) is None
            assert (
                await db.scalar(select(SysUser.id).where(SysUser.id == demo_user_id))
            ) == demo_user_id
            assert (
                await db.scalar(
                    select(ProjectMember.id).where(
                        ProjectMember.project_id == project_id,
                        ProjectMember.user_id == demo_user_id,
                    )
                )
            ) is None
            assert (
                await db.scalar(
                    select(DomainMember.id).where(
                        DomainMember.domain_id == domain_id,
                        DomainMember.user_id == demo_user_id,
                    )
                )
            ) is None
            assert (
                await db.execute(
                    select(sys_user_role.c.role_id).where(
                        sys_user_role.c.user_id == demo_user_id,
                        sys_user_role.c.role_id == temp_role_id,
                    )
                )
            ).first() is None
            assert (
                await db.scalar(
                    select(ProjectInvite.id).where(ProjectInvite.id == invite_id)
                )
            ) is None
    finally:
        async with open_bypass_session() as db:
            if temp_role_id is not None:
                if invite_id is not None:
                    await db.execute(
                        delete(ProjectInvite).where(ProjectInvite.id == invite_id)
                    )
                await db.execute(
                    delete(ProjectInvite).where(
                        ProjectInvite.role_id == temp_role_id
                    )
                )
                await db.execute(
                    delete(ProjectMember).where(
                        ProjectMember.role_id == temp_role_id
                    )
                )
                await db.execute(
                    delete(DomainMember).where(
                        DomainMember.role_id == temp_role_id
                    )
                )
                await db.execute(
                    delete(sys_user_role).where(
                        sys_user_role.c.role_id == temp_role_id
                    )
                )
            for user_id in (temp_user_id, demo_user_id):
                if user_id is not None:
                    await db.execute(
                        delete(ProjectMember).where(
                            ProjectMember.user_id == user_id
                        )
                    )
                    await db.execute(
                        delete(DomainMember).where(DomainMember.user_id == user_id)
                    )
                    await db.execute(
                        delete(sys_user_role).where(
                            sys_user_role.c.user_id == user_id
                        )
                    )
                    await db.execute(delete(SysUser).where(SysUser.id == user_id))
            if temp_role_id is not None:
                await db.execute(delete(SysRole).where(SysRole.id == temp_role_id))
            await db.commit()
