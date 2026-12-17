"""Round 2 WP-02 backend regression: workbench, import, prompts and approvals closure."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timedelta
from io import BytesIO

import httpx
import pytest
from openpyxl import Workbook
from sqlalchemy import delete, select
from starlette.datastructures import UploadFile

from agent_eval.api.v1.candidates import promote_candidate
from agent_eval.api.v1.case_workbench import batch_fields, get_case_facets
from agent_eval.api.v1.cases import (
    create_case,
    export_cases,
    import_cases,
    list_cases,
)
from agent_eval.core.config import settings
from agent_eval.core.context import (
    CurrentUser,
    ProjectInfo,
    project_context,
    user_context,
)
from agent_eval.core.exceptions import ConflictError, ForbiddenError, ValidationError
from agent_eval.core.permissions import ALL_PERMISSION_CODES
from agent_eval.db.base import now as db_now
from agent_eval.db.session import SessionLocal, open_bypass_session
from agent_eval.main import app
from agent_eval.models.approval import ApprovalRequest
from agent_eval.models.candidate import CaseCandidate
from agent_eval.models.case_workbench import CaseFieldDefinition, CaseSavedView
from agent_eval.models.environment import Environment
from agent_eval.models.notification import NotificationDelivery, NotificationEvent
from agent_eval.models.prompt_template import PromptTemplate, PromptTemplateVersion
from agent_eval.models.test_case import TestCase, TestCaseRevision
from agent_eval.models.user import SysAuditLog, SysUser
from agent_eval.models.workspace import Project
from agent_eval.schemas.case import CaseCreate
from agent_eval.schemas.case_workbench import BatchFieldsRequest
from agent_eval.schemas.ops import CandidatePromoteRequest
from agent_eval.services.case_flow import service as case_flow_service
from agent_eval.services.case_workbench import fields as field_service

pytestmark = pytest.mark.asyncio

DEV_CODE = "ask-bill-dev"
QA_CODE = "ask-bill-qa"
BASE = "http://t/api/v1"


def _suffix() -> str:
    return uuid.uuid4().hex[:8]


def _user(
    user_id: int = 1,
    username: str = "r2-wp02-tester",
    *,
    is_admin: bool = True,
) -> CurrentUser:
    return CurrentUser(
        id=user_id,
        username=username,
        display_name=username,
        roles=frozenset({"SYSTEM_ADMIN"} if is_admin else {"PROJECT_MAINTAINER"}),
        permissions=frozenset(ALL_PERMISSION_CODES),
        is_admin=is_admin,
    )


async def _project_ids() -> dict[str, int]:
    async with open_bypass_session() as db:
        rows = (
            await db.execute(
                select(Project.code, Project.id).where(
                    Project.code.in_([DEV_CODE, QA_CODE])
                )
            )
        ).all()
    return {str(code): int(pid) for code, pid in rows}


async def _project_info(db, project_id: int) -> ProjectInfo:
    row = (
        await db.execute(
            select(Project.code, Project.stage, Project.domain_id).where(
                Project.id == project_id
            )
        )
    ).one()
    return ProjectInfo(
        id=project_id,
        code=str(row[0]),
        stage=str(row[1]),
        domain_id=int(row[2] or 0),
    )


async def _user_ids() -> list[int]:
    async with open_bypass_session() as db:
        return list(
            (await db.execute(select(SysUser.id).order_by(SysUser.id).limit(3)))
            .scalars()
            .all()
        )


def _xlsx(headers: list[str], rows: list[list[object]]) -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(headers)
    for row in rows:
        sheet.append(row)
    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


async def _export_ids(db, ids: list[int]) -> bytes:
    response = await export_cases(
        format="xlsx",
        case_type=None,
        status=None,
        tag=None,
        environment_id=None,
        grading_mode=None,
        review_status=None,
        owner=None,
        keyword=None,
        case_tier=None,
        risk_level=None,
        priority=None,
        exec_env_id=None,
        exec_status=None,
        lucky_pass_only=False,
        custom_filters=None,
        ids=",".join(str(item) for item in ids),
        db=db,
    )
    return bytes(response.body)


async def _import_xlsx(db, user, content: bytes, *, dry_run: bool):
    upload = UploadFile(filename="cases.xlsx", file=BytesIO(content))
    return await import_cases(
        file=upload,
        dry_run=dry_run,
        on_conflict="upsert",
        db=db,
        user=user,
    )


async def _list_cases(
    db,
    *,
    keyword: str | None = None,
    custom_filters: str | None = None,
):
    return await list_cases(
        case_type=None,
        status=None,
        tag=None,
        environment_id=None,
        grading_mode=None,
        review_status=None,
        owner=None,
        keyword=keyword,
        priority=None,
        case_tier=None,
        risk_level=None,
        exec_env_id=None,
        exec_status=None,
        lucky_pass_only=False,
        custom_filters=custom_filters,
        sort_by="updated_at",
        sort_dir="desc",
        page=1,
        page_size=200,
        db=db,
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


async def _cleanup_prompt_artifacts(
    template_ids: list[int],
    *,
    event_resource_ids: list[str] | None = None,
) -> None:
    async with open_bypass_session() as db:
        if event_resource_ids:
            event_ids = list(
                (
                    await db.execute(
                        select(NotificationEvent.id).where(
                            NotificationEvent.resource_id.in_(event_resource_ids),
                            NotificationEvent.resource_type == "prompt_template",
                        )
                    )
                ).scalars().all()
            )
            if event_ids:
                await db.execute(
                    delete(NotificationDelivery).where(
                        NotificationDelivery.event_id.in_(
                            [int(item) for item in event_ids]
                        )
                    )
                )
                await db.execute(
                    delete(NotificationEvent).where(
                        NotificationEvent.id.in_([int(item) for item in event_ids])
                    )
                )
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
                    SysAuditLog.action.in_(
                        ["prompt:publish_domain", "prompt:rollback", "prompt:version_created"]
                    ),
                    SysAuditLog.resource_id.in_([str(item) for item in template_ids]),
                )
            )
        await db.commit()


# --------------------------------------------------------------------------- #
# R2-A10
# --------------------------------------------------------------------------- #
async def test_r2_a10_delete_field_normalizes_other_personal_view() -> None:
    projects = await _project_ids()
    project_id = projects[DEV_CODE]
    user_ids = await _user_ids()
    assert len(user_ids) >= 2
    owner_id, admin_id = user_ids[0], user_ids[1]
    suffix = _suffix()
    key = f"r2view_{suffix}"
    ref = f"custom:{key}"
    view_id: int | None = None
    field_id: int | None = None
    async with open_bypass_session() as db:
        field = await field_service.create_field_definition(
            db,
            data={
                "key": key,
                "label": f"R2 视图字段 {suffix}",
                "field_type": "TEXT",
            },
            project_id=project_id,
            operator="r2-tester",
        )
        field_id = int(field.id)
        view = CaseSavedView(
            project_id=project_id,
            owner_user_id=owner_id,
            scope="PERSONAL",
            name=f"R2 他人个人视图 {suffix}",
            description=None,
            config={
                "schema_version": 2,
                "layout": "TABLE",
                "density": "COMFORTABLE",
                "groupBy": ref,
                "sortBy": "updated_at",
                "sortDir": "desc",
                "explorer": {
                    "visible": True,
                    "facetField": ref,
                    "showTags": True,
                },
                "searchFields": ["keyword", ref],
                "presetRules": [{"field": ref, "value": "x"}],
                "columns": [
                    {"key": "code", "visible": True, "pinned": False},
                    {"key": ref, "visible": True, "pinned": False},
                ],
            },
            created_by="r2-tester",
            updated_by="r2-tester",
        )
        db.add(view)
        await db.commit()
        view_id = int(view.id)
    try:
        # 普通 RLS 会话：admin 看不到 owner 的 PERSONAL 视图，删除字段必须仍能归一化落库。
        with project_context(project_id, "DEV", bypass_rls=False), user_context(admin_id):
            async with SessionLocal() as db:
                await field_service.delete_field_definition(
                    db,
                    field_id=int(field_id),
                    project_id=project_id,
                    operator="r2-admin",
                )
        async with open_bypass_session() as db:
            stored_field = await db.get(CaseFieldDefinition, int(field_id))
            stored_view = await db.get(CaseSavedView, int(view_id))
            assert stored_field is not None and stored_field.deleted_at is not None
            assert stored_view is not None
            assert stored_view.config["groupBy"] == ""
            assert stored_view.config["explorer"]["facetField"] == "case_tier"
            assert stored_view.config["searchFields"] == ["keyword"]
            assert stored_view.config["presetRules"] == []
            assert stored_view.config["columns"] == [
                {"key": "code", "visible": True, "pinned": False}
            ]
    finally:
        async with open_bypass_session() as db:
            if view_id is not None:
                await db.execute(
                    delete(CaseSavedView).where(CaseSavedView.id == view_id)
                )
            if field_id is not None:
                await db.execute(
                    delete(CaseFieldDefinition).where(
                        CaseFieldDefinition.id == field_id
                    )
                )
            await db.commit()


# --------------------------------------------------------------------------- #
# R2-A11
# --------------------------------------------------------------------------- #
async def test_r2_a11_promote_candidate_custom_field_and_env_gates() -> None:
    projects = await _project_ids()
    project_id = projects[DEV_CODE]
    suffix = _suffix()
    user_ids = await _user_ids()
    assert len(user_ids) >= 2
    actor_id, owner_id = user_ids[0], user_ids[1]
    if actor_id == owner_id:
        owner_id = user_ids[2] if len(user_ids) > 2 else owner_id + 1
    user = _user(user_id=actor_id, username=f"r2-promote-{suffix}")
    field_ids: list[int] = []
    candidate_ids: list[int] = []
    created_case_ids: list[int] = []
    environment_id: int | None = None
    keys = {
        "req": f"r2req_{suffix}",
        "num": f"r2num_{suffix}",
        "sel": f"r2sel_{suffix}",
        "def": f"r2def_{suffix}",
    }
    async with open_bypass_session() as db:
        try:
            for key, label, field_type, extra in (
                (keys["req"], "R2 必填", "TEXT", {"required": True}),
                (keys["num"], "R2 数值", "NUMBER", {}),
                (
                    keys["sel"],
                    "R2 选项",
                    "SELECT",
                    {"options": [{"value": "A", "label": "A"}, {"value": "B", "label": "B"}]},
                ),
                (keys["def"], "R2 默认", "TEXT", {"default_value": "D"}),
            ):
                field = await field_service.create_field_definition(
                    db,
                    data={
                        "key": key,
                        "label": f"{label} {suffix}",
                        "field_type": field_type,
                        **extra,
                    },
                    project_id=project_id,
                    operator=user.username,
                )
                field_ids.append(int(field.id))

            async def _candidate(**extra) -> int:
                row = CaseCandidate(
                    project_id=project_id,
                    source="MANUAL",
                    raw_question=f"候选问题 {suffix}",
                    draft={"query": "候选输入", "case_type": "SINGLE"},
                    status="NEW",
                    **extra,
                )
                db.add(row)
                await db.flush()
                candidate_ids.append(int(row.id))
                return int(row.id)

            with project_context(project_id, "DEV", bypass_rls=True):
                # 未知键 -> 422（ValidationError）
                cid_unknown = await _candidate()
                await db.commit()
                with pytest.raises(ValidationError, match="未识别的自定义字段"):
                    await promote_candidate(
                        cid_unknown,
                        CandidatePromoteRequest(
                            code=f"R2A11-U-{suffix}",
                            case={"custom_fields": {f"bogus_{suffix}": "x"}},
                        ),
                        db=db,
                        user=user,
                    )
                await db.rollback()

                # 缺失必填 -> 422
                cid_required = await _candidate()
                await db.commit()
                with pytest.raises(ValidationError, match="缺少必填"):
                    await promote_candidate(
                        cid_required,
                        CandidatePromoteRequest(
                            code=f"R2A11-R-{suffix}",
                            case={"custom_fields": {keys["num"]: 1}},
                        ),
                        db=db,
                        user=user,
                    )
                await db.rollback()

                # 类型错误 -> 422
                cid_type = await _candidate()
                await db.commit()
                with pytest.raises(ValidationError, match="NUMBER 字段必须是数值"):
                    await promote_candidate(
                        cid_type,
                        CandidatePromoteRequest(
                            code=f"R2A11-T-{suffix}",
                            case={
                                "custom_fields": {
                                    keys["req"]: "ok",
                                    keys["num"]: "not-a-number",
                                }
                            },
                        ),
                        db=db,
                        user=user,
                    )
                await db.rollback()

                # 非法选项 -> 422
                cid_option = await _candidate()
                await db.commit()
                with pytest.raises(ValidationError, match="不在选项范围"):
                    await promote_candidate(
                        cid_option,
                        CandidatePromoteRequest(
                            code=f"R2A11-O-{suffix}",
                            case={
                                "custom_fields": {
                                    keys["req"]: "ok",
                                    keys["num"]: 1,
                                    keys["sel"]: "Z",
                                }
                            },
                        ),
                        db=db,
                        user=user,
                    )
                await db.rollback()

                # 合法转正注入默认值，写入 promoted_case_id
                cid_ok = await _candidate()
                await db.commit()
                outcome = await promote_candidate(
                    cid_ok,
                    CandidatePromoteRequest(
                        code=f"R2A11-OK-{suffix}",
                        case={
                            "custom_fields": {
                                keys["req"]: "ok",
                                keys["num"]: 7,
                                keys["sel"]: "A",
                            }
                        },
                    ),
                    db=db,
                    user=user,
                )
                created_case_ids.append(int(outcome.case_id))
                case_row = await db.get(TestCase, int(outcome.case_id))
                candidate_row = await db.get(CaseCandidate, cid_ok)
                assert case_row is not None and candidate_row is not None
                assert case_row.project_id == project_id
                assert case_row.custom_fields == {
                    keys["req"]: "ok",
                    keys["num"]: 7,
                    keys["sel"]: "A",
                    keys["def"]: "D",
                }
                assert candidate_row.status == "PROMOTED"
                assert candidate_row.promoted_case_id == outcome.case_id

                # 环境归属校验：不得绑定他人 PERSONAL 环境
                owner_env = Environment(
                    project_id=project_id,
                    code=f"R2A11-ENV-{suffix}",
                    name=f"他人环境 {suffix}",
                    base_url="http://127.0.0.1:9",
                    visibility="PERSONAL",
                    owner_user_id=owner_id,
                )
                db.add(owner_env)
                await db.flush()
                environment_id = int(owner_env.id)
                cid_env = await _candidate(environment_id=environment_id)
                await db.commit()
                non_admin = _user(
                    user_id=actor_id, username=user.username, is_admin=False
                )
                with pytest.raises(ForbiddenError):
                    await promote_candidate(
                        cid_env,
                        CandidatePromoteRequest(
                            code=f"R2A11-ENV-{suffix}",
                            case={
                                "custom_fields": {
                                    keys["req"]: "ok",
                                    keys["num"]: 1,
                                    keys["sel"]: "A",
                                }
                            },
                        ),
                        db=db,
                        user=non_admin,
                    )
                await db.rollback()
                candidate_env = await db.get(CaseCandidate, cid_env)
                assert candidate_env is not None
                assert candidate_env.status != "PROMOTED"
                assert candidate_env.promoted_case_id is None
        finally:
            async with open_bypass_session() as cleanup_db:
                if created_case_ids:
                    await cleanup_db.execute(
                        delete(TestCaseRevision).where(
                            TestCaseRevision.case_id.in_(created_case_ids)
                        )
                    )
                    await cleanup_db.execute(
                        delete(TestCase).where(TestCase.id.in_(created_case_ids))
                    )
                if candidate_ids:
                    await cleanup_db.execute(
                        delete(CaseCandidate).where(
                            CaseCandidate.id.in_(candidate_ids)
                        )
                    )
                if environment_id is not None:
                    await cleanup_db.execute(
                        delete(Environment).where(Environment.id == environment_id)
                    )
                if field_ids:
                    await cleanup_db.execute(
                        delete(CaseFieldDefinition).where(
                            CaseFieldDefinition.id.in_(field_ids)
                        )
                    )
                await cleanup_db.commit()


# --------------------------------------------------------------------------- #
# R2-A12 / R2-A13
# --------------------------------------------------------------------------- #
async def test_r2_a12_a13_excel_soft_deleted_types_and_partial_upsert() -> None:
    projects = await _project_ids()
    project_id = projects[DEV_CODE]
    suffix = _suffix()
    user = _user()
    keys = {
        "num": f"r2xnum_{suffix}",
        "bool": f"r2xbool_{suffix}",
        "multi": f"r2xmulti_{suffix}",
    }
    field_ids: list[int] = []
    case_ids: list[int] = []
    async with open_bypass_session() as db:
        try:
            for key, label, field_type, extra in (
                (keys["num"], "R2 Excel 数值", "NUMBER", {}),
                (keys["bool"], "R2 Excel 布尔", "BOOLEAN", {}),
                (
                    keys["multi"],
                    "R2 Excel 多选",
                    "MULTI_SELECT",
                    {
                        "options": [
                            {"value": "A", "label": "A"},
                            {"value": "B", "label": "B"},
                        ]
                    },
                ),
            ):
                field = await field_service.create_field_definition(
                    db,
                    data={
                        "key": key,
                        "label": f"{label} {suffix}",
                        "field_type": field_type,
                        **extra,
                    },
                    project_id=project_id,
                    operator=user.username,
                )
                field_ids.append(int(field.id))

            full_case = TestCase(
                project_id=project_id,
                code=f"R2-A12-{suffix}",
                name=f"R2 类型往返 {suffix}",
                case_type="SINGLE",
                query="测试",
                tags=[],
                request_variables={},
                judge_model_ids=[],
                custom_fields={
                    keys["num"]: 42,
                    keys["bool"]: True,
                    keys["multi"]: ["A", "B"],
                },
                current_version=1,
                created_by=user.username,
                updated_by=user.username,
                lineage_key=uuid.uuid4().hex,
            )
            partial_case = TestCase(
                project_id=project_id,
                code=f"R2-A13-{suffix}",
                name=f"R2 局部列原值 {suffix}",
                case_type="SINGLE",
                query="测试",
                tags=[],
                request_variables={},
                judge_model_ids=[],
                status="DISABLED",
                priority="P0",
                current_version=1,
                created_by=user.username,
                updated_by=user.username,
                lineage_key=uuid.uuid4().hex,
            )
            db.add_all([full_case, partial_case])
            await db.commit()
            full_id, partial_id = int(full_case.id), int(partial_case.id)
            case_ids.extend([full_id, partial_id])
            for field_id in field_ids:
                await field_service.delete_field_definition(
                    db,
                    field_id=field_id,
                    project_id=project_id,
                    operator=user.username,
                )
            with project_context(project_id, "DEV", bypass_rls=True):
                exported = await _export_ids(db, [full_id])
                for dry_run in (True, False):
                    result = await _import_xlsx(
                        db, user, exported, dry_run=dry_run
                    )
                    assert result.total == 1
                    assert result.skipped == 1
                    assert result.updated == 0
                    assert result.failed == 0
                await db.commit()
                db.expire_all()
                reloaded = await db.get(TestCase, full_id)
                assert reloaded is not None
                assert reloaded.current_version == 1
                assert reloaded.custom_fields[keys["num"]] == 42
                assert isinstance(reloaded.custom_fields[keys["num"]], int)
                assert reloaded.custom_fields[keys["bool"]] is True
                assert reloaded.custom_fields[keys["multi"]] == ["A", "B"]

                # R2-A13：仅三列 xlsx upsert 只更新名称，保留状态/优先级。
                headers = [
                    "用例编号",
                    "用例名称",
                    "用例类型(SINGLE/STATIC_MULTI/DYNAMIC_MULTI)",
                ]
                partial_xlsx = _xlsx(
                    headers,
                    [[f"R2-A13-{suffix}", f"R2 局部列改名 {suffix}", "SINGLE"]],
                )
                preview = await _import_xlsx(
                    db, user, partial_xlsx, dry_run=True
                )
                assert preview.updated == 1 and preview.failed == 0
                real = await _import_xlsx(db, user, partial_xlsx, dry_run=False)
                assert real.updated == 1 and real.failed == 0
                db.expire_all()
                updated_partial = await db.get(TestCase, partial_id)
                assert updated_partial is not None
                assert updated_partial.name == f"R2 局部列改名 {suffix}"
                assert updated_partial.status == "DISABLED"
                assert updated_partial.priority == "P0"
                assert updated_partial.current_version == 2
                revisions = (
                    await db.execute(
                        select(TestCaseRevision).where(
                            TestCaseRevision.case_id == partial_id
                        )
                    )
                ).scalars().all()
                assert len(revisions) == 1
        finally:
            async with open_bypass_session() as cleanup_db:
                if case_ids:
                    await cleanup_db.execute(
                        delete(TestCaseRevision).where(
                            TestCaseRevision.case_id.in_(case_ids)
                        )
                    )
                    await cleanup_db.execute(
                        delete(TestCase).where(TestCase.id.in_(case_ids))
                    )
                if field_ids:
                    await cleanup_db.execute(
                        delete(CaseFieldDefinition).where(
                            CaseFieldDefinition.id.in_(field_ids)
                        )
                    )
                await cleanup_db.commit()


# --------------------------------------------------------------------------- #
# R2-A14
# --------------------------------------------------------------------------- #
async def test_r2_a14_multi_select_facets_and_text_literal_semantics() -> None:
    projects = await _project_ids()
    project_id = projects[DEV_CODE]
    suffix = _suffix()
    user = _user()
    multi_key = f"r2multi_{suffix}"
    text_key = f"r2text_{suffix}"
    opt_a, opt_b, opt_c = (
        f"A-{suffix}",
        f"B-{suffix}",
        f"C-{suffix}",
    )
    literal = f'["{opt_a}","{opt_b}"]'
    field_ids: list[int] = []
    case_ids: list[int] = []
    async with open_bypass_session() as db:
        try:
            multi_field = await field_service.create_field_definition(
                db,
                data={
                    "key": multi_key,
                    "label": f"R2 多选分面 {suffix}",
                    "field_type": "MULTI_SELECT",
                    "options": [
                        {"value": opt_a, "label": opt_a},
                        {"value": opt_b, "label": opt_b},
                        {"value": opt_c, "label": opt_c},
                    ],
                },
                project_id=project_id,
                operator=user.username,
            )
            text_field = await field_service.create_field_definition(
                db,
                data={
                    "key": text_key,
                    "label": f"R2 文本字面量 {suffix}",
                    "field_type": "TEXT",
                },
                project_id=project_id,
                operator=user.username,
            )
            field_ids.extend([int(multi_field.id), int(text_field.id)])
            project = await _project_info(db, project_id)
            with project_context(project_id, "DEV", bypass_rls=True):
                baseline = await get_case_facets(
                    facet_field=f"custom:{multi_key}", db=db, project=project
                )
                baseline_unset = next(
                    (
                        item.count
                        for item in baseline.items
                        if item.value == "未设置"
                    ),
                    None,
                )
                if baseline_unset is None:
                    # no bucket means zero cases in unset bucket
                    baseline_unset = 0
                baseline_total = baseline.total

            cases = [
                TestCase(
                    project_id=project_id,
                    code=f"R2-A14-{suffix}-1",
                    name=f"R2 A14 1 {suffix}",
                    case_type="SINGLE",
                    query="q",
                    custom_fields={multi_key: [opt_a, opt_b]},
                    lineage_key=uuid.uuid4().hex,
                ),
                TestCase(
                    project_id=project_id,
                    code=f"R2-A14-{suffix}-2",
                    name=f"R2 A14 2 {suffix}",
                    case_type="SINGLE",
                    query="q",
                    custom_fields={multi_key: [opt_a]},
                    lineage_key=uuid.uuid4().hex,
                ),
                TestCase(
                    project_id=project_id,
                    code=f"R2-A14-{suffix}-3",
                    name=f"R2 A14 3 {suffix}",
                    case_type="SINGLE",
                    query="q",
                    custom_fields={multi_key: [opt_b, opt_c]},
                    lineage_key=uuid.uuid4().hex,
                ),
                TestCase(
                    project_id=project_id,
                    code=f"R2-A14-{suffix}-4",
                    name=f"R2 A14 4 {suffix}",
                    case_type="SINGLE",
                    query="q",
                    custom_fields={text_key: literal},
                    lineage_key=uuid.uuid4().hex,
                ),
            ]
            db.add_all(cases)
            await db.commit()
            case_ids = [int(item.id) for item in cases]
            text_case_id = case_ids[3]

            with project_context(project_id, "DEV", bypass_rls=True):
                facets = await get_case_facets(
                    facet_field=f"custom:{multi_key}", db=db, project=project
                )
                counts = {item.value: item.count for item in facets.items}
                assert counts[opt_a] == 2
                assert counts[opt_b] == 2
                assert counts[opt_c] == 1
                assert counts["未设置"] == baseline_unset + 1
                assert facets.total == baseline_total + len(cases)
                # bucket 计数 == 点击单选项筛选 total
                for value, expected in ((opt_a, 2), (opt_b, 2), (opt_c, 1)):
                    filtered = await _list_cases(
                        db,
                        keyword=suffix,
                        custom_filters=json.dumps({multi_key: value}),
                    )
                    assert filtered.total == expected
                unset_filtered = await _list_cases(
                    db,
                    keyword=suffix,
                    custom_filters=json.dumps({multi_key: "__EMPTY__"}),
                )
                assert unset_filtered.total == 1

                # 普通 TEXT 字段的字面量 JSON 数组文本不得被解析成数组选项
                text_facets = await get_case_facets(
                    facet_field=f"custom:{text_key}", db=db, project=project
                )
                text_counts = {item.value: item.count for item in text_facets.items}
                assert text_counts[literal] == 1
                assert opt_a not in text_counts
                assert opt_b not in text_counts
                text_filtered = await _list_cases(
                    db,
                    keyword=suffix,
                    custom_filters=json.dumps({text_key: literal}),
                )
                assert text_filtered.total == 1
                assert text_filtered.items[0].id == text_case_id
        finally:
            async with open_bypass_session() as cleanup_db:
                if case_ids:
                    await cleanup_db.execute(
                        delete(TestCase).where(TestCase.id.in_(case_ids))
                    )
                if field_ids:
                    await cleanup_db.execute(
                        delete(CaseFieldDefinition).where(
                            CaseFieldDefinition.id.in_(field_ids)
                        )
                    )
                await cleanup_db.commit()


# --------------------------------------------------------------------------- #
# R2-A19
# --------------------------------------------------------------------------- #
async def test_r2_a19_batch_fields_counts_final_tag_diff_only() -> None:
    projects = await _project_ids()
    project_id = projects[DEV_CODE]
    suffix = _suffix()
    user_ids = await _user_ids()
    user = _user(user_id=user_ids[0], username=f"r2-batch-{suffix}")
    case_ids: list[int] = []
    async with open_bypass_session() as db:
        try:
            project = await _project_info(db, project_id)
            noop_case = TestCase(
                project_id=project_id,
                code=f"R2-A19-N-{suffix}",
                name=f"R2 标签无变化 {suffix}",
                case_type="SINGLE",
                query="q",
                tags=[],
                lineage_key=uuid.uuid4().hex,
            )
            changed_case = TestCase(
                project_id=project_id,
                code=f"R2-A19-C-{suffix}",
                name=f"R2 标签变化 {suffix}",
                case_type="SINGLE",
                query="q",
                tags=["a", "b"],
                lineage_key=uuid.uuid4().hex,
            )
            db.add_all([noop_case, changed_case])
            await db.commit()
            noop_id, changed_id = int(noop_case.id), int(changed_case.id)
            case_ids = [noop_id, changed_id]
            async with open_bypass_session() as audit_db:
                before_max = (
                    await audit_db.execute(
                        select(SysAuditLog.id).order_by(SysAuditLog.id.desc()).limit(1)
                    )
                ).scalar_one_or_none() or 0
            with project_context(project_id, "DEV", bypass_rls=True):
                noop = await batch_fields(
                    BatchFieldsRequest(
                        case_ids=[noop_id], add_tags=["x"], remove_tags=["x"]
                    ),
                    db=db,
                    user=user,
                    project=project,
                )
            assert noop.updated == 0
            assert noop.tags_added == 0
            assert noop.tags_removed == 0
            with project_context(project_id, "DEV", bypass_rls=True):
                changed = await batch_fields(
                    BatchFieldsRequest(
                        case_ids=[changed_id],
                        add_tags=["b", "c"],
                        remove_tags=["b"],
                    ),
                    db=db,
                    user=user,
                    project=project,
                )
            assert changed.updated == 1
            assert changed.tags_added == 1
            assert changed.tags_removed == 1
            row = await db.get(TestCase, changed_id)
            assert row is not None
            assert set(row.tags or []) == {"a", "c"}
            async with open_bypass_session() as cleanup_db:
                await cleanup_db.execute(
                    delete(SysAuditLog).where(
                        SysAuditLog.id > before_max,
                        SysAuditLog.action == "case:batch_fields",
                        SysAuditLog.actor_username == user.username,
                    )
                )
                await cleanup_db.commit()
        finally:
            async with open_bypass_session() as cleanup_db:
                if case_ids:
                    await cleanup_db.execute(
                        delete(TestCaseRevision).where(
                            TestCaseRevision.case_id.in_(case_ids)
                        )
                    )
                    await cleanup_db.execute(
                        delete(TestCase).where(TestCase.id.in_(case_ids))
                    )
                await cleanup_db.commit()


# --------------------------------------------------------------------------- #
# R2-A15 / R2-D05 / R2-D06
# --------------------------------------------------------------------------- #
async def test_r2_a15_d05_d06_prompt_publish_event_lineage_and_rollback() -> None:
    projects = await _project_ids()
    qa_id = projects[QA_CODE]
    suffix = _suffix()
    source_code = f"R2P-{suffix}"
    fork_code = f"R2P-FORK-{suffix}"
    template_ids: list[int] = []
    event_resource_ids: list[str] = []
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
            headers = await _admin_headers(client, qa_id)
            created = await client.post(
                "/prompts",
                headers=headers,
                json={
                    "code": source_code,
                    "name": f"R2 Prompt {suffix}",
                    "template_type": "LLM_JUDGE",
                    "content": f"prompt content v1 {suffix}",
                    "changelog": "v1",
                    "scope": "STAGE",
                },
            )
            assert created.status_code == 200, created.text
            source_id = int(created.json()["id"])
            template_ids.append(source_id)

            published = await client.post(
                f"/prompts/{source_id}/publish-to-domain",
                headers=headers,
                json={"overwrite_existing": True},
            )
            assert published.status_code == 200, published.text
            target_id = int(published.json()["id"])
            target_code = str(published.json()["code"])
            template_ids.append(target_id)
            event_resource_ids.append(str(target_id))
            assert published.json()["current_version"] == 1
            assert target_code == source_code
            source_detail = await client.get(
                f"/prompts/{source_id}", headers=headers
            )
            assert source_detail.status_code == 200, source_detail.text
            assert source_detail.json()["forked_from_id"] == target_id
            assert source_detail.json()["forked_from_version"] == 1

            async with open_bypass_session() as db:
                events = list(
                    (
                        await db.execute(
                            select(NotificationEvent.id).where(
                                NotificationEvent.event_type
                                == "prompt.publish_domain",
                                NotificationEvent.resource_type
                                == "prompt_template",
                                NotificationEvent.resource_id == str(target_id),
                            )
                        )
                    ).scalars().all()
                )
                audits = list(
                    (
                        await db.execute(
                            select(SysAuditLog.id).where(
                                SysAuditLog.action == "prompt:publish_domain",
                                SysAuditLog.resource_id == str(target_id),
                            )
                        )
                    ).scalars().all()
                )
            assert len(events) == 1
            assert len(audits) == 1

            # 无变化重复发布幂等跳过：不生成新版本/新事件/新审计
            repeated = await client.post(
                f"/prompts/{source_id}/publish-to-domain",
                headers=headers,
                json={"overwrite_existing": True},
            )
            assert repeated.status_code == 200, repeated.text
            assert repeated.json()["id"] == target_id
            assert repeated.json()["current_version"] == 1
            async with open_bypass_session() as db:
                version_numbers = list(
                    (
                        await db.execute(
                            select(PromptTemplateVersion.version)
                            .where(PromptTemplateVersion.template_id == target_id)
                            .order_by(PromptTemplateVersion.version)
                        )
                    ).scalars().all()
                )
                events = list(
                    (
                        await db.execute(
                            select(NotificationEvent.id).where(
                                NotificationEvent.event_type
                                == "prompt.publish_domain",
                                NotificationEvent.resource_id == str(target_id),
                            )
                        )
                    ).scalars().all()
                )
                audits = list(
                    (
                        await db.execute(
                            select(SysAuditLog.id).where(
                                SysAuditLog.action == "prompt:publish_domain",
                                SysAuditLog.resource_id == str(target_id),
                            )
                        )
                    ).scalars().all()
                )
            assert version_numbers == [1]
            assert len(events) == 1
            assert len(audits) == 1

            # D05：fork 改名后仍按 forked_from_id 回写原父模板，项目不新增改名 code
            forked = await client.post(
                f"/prompts/{target_id}/fork",
                headers=headers,
                json={"code": fork_code, "name": f"改名 fork {suffix}"},
            )
            assert forked.status_code == 201, forked.text
            fork_id = int(forked.json()["id"])
            template_ids.append(fork_id)
            assert forked.json()["forked_from_id"] == target_id
            nochange_fork = await client.post(
                f"/prompts/{fork_id}/publish-to-domain",
                headers=headers,
                json={"overwrite_existing": True},
            )
            assert nochange_fork.status_code == 200, nochange_fork.text
            assert nochange_fork.json()["id"] == target_id
            assert nochange_fork.json()["current_version"] == 1

            fork_v2 = await client.post(
                f"/prompts/{fork_id}/versions",
                headers=headers,
                json={
                    "content": f"prompt content fork v2 {suffix}",
                    "changelog": "fork v2",
                },
            )
            assert fork_v2.status_code == 200, fork_v2.text
            assert fork_v2.json()["current_version"] == 2
            changed_publish = await client.post(
                f"/prompts/{fork_id}/publish-to-domain",
                headers=headers,
                json={"overwrite_existing": True},
            )
            assert changed_publish.status_code == 200, changed_publish.text
            assert changed_publish.json()["id"] == target_id
            assert changed_publish.json()["current_version"] == 2
            async with open_bypass_session() as db:
                domain_template = await db.get(PromptTemplate, target_id)
                assert domain_template is not None
                renamed = (
                    await db.execute(
                        select(PromptTemplate.id).where(
                            PromptTemplate.project_id.is_(None),
                            PromptTemplate.domain_id == domain_template.domain_id,
                            PromptTemplate.code == fork_code,
                        )
                    )
                ).scalar_one_or_none()
                assert renamed is None
                fork_row = await db.get(PromptTemplate, fork_id)
                assert fork_row is not None
                assert fork_row.forked_from_id == target_id
                assert fork_row.forked_from_version == 2
                target_versions = list(
                    (
                        await db.execute(
                            select(PromptTemplateVersion)
                            .where(PromptTemplateVersion.template_id == target_id)
                            .order_by(PromptTemplateVersion.version)
                        )
                    ).scalars().all()
                )
                assert [item.version for item in target_versions] == [1, 2]
                v1_content = target_versions[0].content

            # R2-D06：回滚到 v1 生成新版本 + 审计
            rolled = await client.post(
                f"/prompts/{target_id}/rollback",
                headers=headers,
                json={"target_version": 1, "changelog": "回滚到 v1"},
            )
            assert rolled.status_code == 200, rolled.text
            assert rolled.json()["current_version"] == 3
            async with open_bypass_session() as db:
                version_3 = (
                    await db.execute(
                        select(PromptTemplateVersion).where(
                            PromptTemplateVersion.template_id == target_id,
                            PromptTemplateVersion.version == 3,
                        )
                    )
                ).scalar_one_or_none()
                assert version_3 is not None and version_3.content == v1_content
                rollback_audit = (
                    await db.execute(
                        select(SysAuditLog.id).where(
                            SysAuditLog.action == "prompt:rollback",
                            SysAuditLog.resource_id == str(target_id),
                        )
                    )
                ).scalar_one_or_none()
                assert rollback_audit is not None
            missing = await client.post(
                f"/prompts/{target_id}/rollback",
                headers=headers,
                json={"target_version": 999},
            )
            assert missing.status_code == 404
    finally:
        await _cleanup_prompt_artifacts(
            template_ids, event_resource_ids=event_resource_ids
        )


# --------------------------------------------------------------------------- #
# R2-A16
# --------------------------------------------------------------------------- #
async def test_r2_a16_concurrent_prompt_version_publish_serializes() -> None:
    projects = await _project_ids()
    qa_id = projects[QA_CODE]
    suffix = _suffix()
    template_ids: list[int] = []
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
            headers = await _admin_headers(client, qa_id)
            created = await client.post(
                "/prompts",
                headers=headers,
                json={
                    "code": f"R2CON-{suffix}",
                    "name": f"R2 并发 Prompt {suffix}",
                    "template_type": "LLM_JUDGE",
                    "content": f"prompt v1 {suffix}",
                    "changelog": "v1",
                    "scope": "STAGE",
                },
            )
            assert created.status_code == 200, created.text
            template_id = int(created.json()["id"])
            template_ids.append(template_id)
            content_a = f"prompt concurrent A {suffix}"
            content_b = f"prompt concurrent B {suffix}"
            async with open_bypass_session() as lock_db:
                await lock_db.execute(
                    select(PromptTemplate)
                    .where(PromptTemplate.id == template_id)
                    .with_for_update()
                )
                task_a = asyncio.create_task(
                    client.post(
                        f"/prompts/{template_id}/versions",
                        headers=headers,
                        json={"content": content_a, "changelog": "A"},
                    )
                )
                task_b = asyncio.create_task(
                    client.post(
                        f"/prompts/{template_id}/versions",
                        headers=headers,
                        json={"content": content_b, "changelog": "B"},
                    )
                )
                await asyncio.sleep(0.5)
                await lock_db.rollback()
                response_a, response_b = await asyncio.gather(task_a, task_b)
            assert response_a.status_code == 200, response_a.text
            assert response_b.status_code == 200, response_b.text
            versions_returned = {
                int(response_a.json()["current_version"]),
                int(response_b.json()["current_version"]),
            }
            assert versions_returned == {2, 3}
            async with open_bypass_session() as db:
                rows = list(
                    (
                        await db.execute(
                            select(PromptTemplateVersion)
                            .where(PromptTemplateVersion.template_id == template_id)
                            .order_by(PromptTemplateVersion.version)
                        )
                    ).scalars().all()
                )
                assert [item.version for item in rows] == [1, 2, 3]
                assert {item.content for item in rows if item.version > 1} == {
                    content_a,
                    content_b,
                }
    finally:
        await _cleanup_prompt_artifacts(template_ids)


# --------------------------------------------------------------------------- #
# R2-A50
# --------------------------------------------------------------------------- #
async def test_r2_a50_prompt_list_stable_desc_pagination_over_200() -> None:
    projects = await _project_ids()
    dev_id = projects[DEV_CODE]
    suffix = _suffix()
    prefix = f"R2A50-{suffix}-"
    template_ids: list[int] = []
    base_time = datetime(2026, 1, 1, 0, 0, 0)
    transport = httpx.ASGITransport(app=app)
    try:
        async with open_bypass_session() as db:
            rows = [
                PromptTemplate(
                    code=f"{prefix}{index:03d}",
                    name=f"R2A50 模板 {index} {suffix}",
                    template_type="LLM_JUDGE",
                    current_version=1,
                    ref_count=0,
                    is_builtin=False,
                    is_active=True,
                    project_id=dev_id,
                    created_by="r2-tester",
                    updated_by="r2-tester",
                    created_at=base_time + timedelta(seconds=index),
                    updated_at=base_time + timedelta(seconds=index),
                )
                for index in range(205)
            ]
            db.add_all(rows)
            await db.commit()
            template_ids = [int(item.id) for item in rows]
        expected_order = template_ids[::-1]
        async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
            headers = await _admin_headers(client, dev_id)
            page1 = await client.get(
                "/prompts",
                headers=headers,
                params={"keyword": prefix, "page": 1, "page_size": 200},
            )
            assert page1.status_code == 200, page1.text
            body1 = page1.json()
            assert body1["total"] == 205
            assert len(body1["items"]) == 200
            page2 = await client.get(
                "/prompts",
                headers=headers,
                params={"keyword": prefix, "page": 2, "page_size": 200},
            )
            assert page2.status_code == 200, page2.text
            body2 = page2.json()
            assert body2["total"] == 205
            assert len(body2["items"]) == 5
            ids_page1 = [int(item["id"]) for item in body1["items"]]
            ids_page2 = [int(item["id"]) for item in body2["items"]]
            assert ids_page1 == expected_order[:200]
            assert ids_page2 == expected_order[200:]
    finally:
        if template_ids:
            async with open_bypass_session() as db:
                await db.execute(
                    delete(PromptTemplate).where(PromptTemplate.id.in_(template_ids))
                )
                await db.commit()


# --------------------------------------------------------------------------- #
# R2-D07
# --------------------------------------------------------------------------- #
async def test_r2_d07_soft_deleted_case_code_conflict_reports_recycle_id() -> None:
    projects = await _project_ids()
    project_id = projects[DEV_CODE]
    suffix = _suffix()
    user = _user()
    code = f"R2D07-{suffix}"
    trashed_id: int | None = None
    async with open_bypass_session() as db:
        try:
            trashed = TestCase(
                project_id=project_id,
                code=code,
                name=f"回收站用例 {suffix}",
                case_type="SINGLE",
                query="q",
                status="DISABLED",
                deleted_at=db_now(),
                deleted_from_status="ACTIVE",
                lineage_key=uuid.uuid4().hex,
            )
            db.add(trashed)
            await db.commit()
            trashed_id = int(trashed.id)
            with project_context(project_id, "DEV", bypass_rls=True):
                with pytest.raises(ConflictError) as create_exc:
                    await create_case(
                        CaseCreate(
                            code=code,
                            name=f"新建用例 {suffix}",
                            case_type="SINGLE",
                            query="q",
                        ),
                        db=db,
                        user=user,
                    )
                await db.rollback()
                create_message = str(create_exc.value)
                assert str(trashed_id) in create_message
                assert "回收站" in create_message
                assert "恢复" in create_message
                assert "更换编号" in create_message

                content = _xlsx(
                    [
                        "用例编号",
                        "用例名称",
                        "用例类型(SINGLE/STATIC_MULTI/DYNAMIC_MULTI)",
                    ],
                    [[code, f"导入用例 {suffix}", "SINGLE"]],
                )
                upload = UploadFile(filename="cases.xlsx", file=BytesIO(content))
                result = await import_cases(
                    file=upload,
                    dry_run=True,
                    on_conflict="upsert",
                    db=db,
                    user=user,
                )
                assert result.failed == 1
                assert result.created == 0
                message = result.errors[0].message
                assert str(trashed_id) in message
                assert "回收站" in message
                assert "恢复" in message
                assert "更换编号" in message
        finally:
            if trashed_id is not None:
                async with open_bypass_session() as cleanup_db:
                    await cleanup_db.execute(
                        delete(TestCase).where(TestCase.id == trashed_id)
                    )
                    await cleanup_db.commit()


# --------------------------------------------------------------------------- #
# R2-D08
# --------------------------------------------------------------------------- #
async def test_r2_d08_dev_transfer_approval_sets_promoted_case_id() -> None:
    projects = await _project_ids()
    qa_id = projects[QA_CODE]
    dev_id = projects[DEV_CODE]
    suffix = _suffix()
    reviewer = _user(username=f"r2-reviewer-{suffix}")
    candidate_id: int | None = None
    approval_id: int | None = None
    target_case_id: int | None = None
    async with open_bypass_session() as db:
        try:
            source = await db.get(Project, qa_id)
            target = await db.get(Project, dev_id)
            assert source is not None and target is not None
            candidate = CaseCandidate(
                project_id=qa_id,
                source="TRACE",
                raw_question=f"转交 DEV 候选 {suffix}",
                draft={
                    "query": "候选问题",
                    "code": f"R2D08-{suffix}",
                    "name": f"转交 DEV 用例 {suffix}",
                    "case_type": "SINGLE",
                    "status": "ACTIVE",
                },
                status="TRIAGED",
            )
            db.add(candidate)
            await db.flush()
            candidate_id = int(candidate.id)
            snapshot = {
                "code": f"R2D08-{suffix}",
                "name": f"转交 DEV 用例 {suffix}",
                "case_type": "SINGLE",
                "status": "ACTIVE",
                "query": "候选问题",
            }
            promotion = case_flow_service._new_flow_approval(
                source=source,
                target=target,
                direction="QA_TO_DEV",
                source_case_id=None,
                source_candidate_id=candidate_id,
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
                submitted_by=reviewer.username,
                requested_by_id=reviewer.id,
                title=f"转交 DEV 审批 {suffix}",
                summary="R2-D08",
            )
            db.add(promotion)
            await db.commit()
            approval_id = int(promotion.id)
            outcome = await case_flow_service._approve_qa_to_dev(
                db,
                promotion,
                reviewer=reviewer,
                comment="同意转交 DEV",
            )
            target_case_id = int(outcome.target_case_id or 0)
            assert target_case_id > 0
            candidate_row = await db.get(CaseCandidate, candidate_id)
            target_case = await db.get(TestCase, target_case_id)
            assert candidate_row is not None and target_case is not None
            assert candidate_row.status == "PROMOTED"
            assert candidate_row.promoted_case_id == target_case_id
            assert target_case.project_id == dev_id
            assert target_case.code == f"R2D08-{suffix}"
        finally:
            async with open_bypass_session() as cleanup_db:
                if target_case_id:
                    await cleanup_db.execute(
                        delete(TestCaseRevision).where(
                            TestCaseRevision.case_id == target_case_id
                        )
                    )
                    await cleanup_db.execute(
                        delete(TestCase).where(TestCase.id == target_case_id)
                    )
                if approval_id:
                    await cleanup_db.execute(
                        delete(ApprovalRequest).where(
                            ApprovalRequest.id == approval_id
                        )
                    )
                if candidate_id:
                    await cleanup_db.execute(
                        delete(CaseCandidate).where(
                            CaseCandidate.id == candidate_id
                        )
                    )
                await cleanup_db.commit()
