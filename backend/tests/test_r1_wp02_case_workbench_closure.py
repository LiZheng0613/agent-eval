"""Round 1 WP-02 回归测试：用例资产工作台、导入导出、协作版本与冷盘 Trace。"""

from __future__ import annotations

import json
import uuid
from io import BytesIO
from types import SimpleNamespace

import pytest
import zstandard as zstd
from openpyxl import load_workbook
from sqlalchemy import delete, select
from starlette.datastructures import UploadFile

from agent_eval.api.v1.case_workbench import batch_fields, get_case_facets
from agent_eval.api.v1.cases import (
    create_case,
    export_cases,
    import_cases,
    list_cases,
    rollback_case,
    update_case,
)
from agent_eval.core.context import (
    CurrentUser,
    ProjectInfo,
    project_context,
)
from agent_eval.core.exceptions import ConflictError, ValidationError
from agent_eval.core.permissions import ALL_PERMISSION_CODES
from agent_eval.db.session import open_bypass_session
from agent_eval.models.approval import ApprovalRequest
from agent_eval.models.candidate import CaseCandidate
from agent_eval.models.case_workbench import (
    CaseExecutionStat,
    CaseFieldDefinition,
    CaseSavedView,
)
from agent_eval.models.environment import Environment
from agent_eval.models.test_case import TestCase, TestCaseRevision
from agent_eval.models.workspace import Project
from agent_eval.schemas.case import (
    CaseCreate,
    CaseUpdate,
    RollbackRequest,
)
from agent_eval.schemas.case_workbench import BatchFieldsRequest
from agent_eval.services.approvals.handlers.case_flow import CaseFlowHandler
from agent_eval.services.case_flow import service as case_flow_service
from agent_eval.services.case_workbench import fields as field_service
from agent_eval.services.case_workbench import views as view_service
from agent_eval.services.io.excel import EXCEL_COLUMNS
from agent_eval.services.revision.snapshot import build_snapshot
from agent_eval.services.storage.trace_store import TraceFileStore, trace_store
from agent_eval.services.telemetry.refresh_guard import (
    TRACE_CORRUPT_REASON,
    telemetry_refresh_block_reason,
)

pytestmark = pytest.mark.asyncio

DEV_CODE = "ask-bill-dev"
QA_CODE = "ask-bill-qa"


def _suffix() -> str:
    return uuid.uuid4().hex[:8]


def _user(user_id: int = 1, username: str = "wp02-tester") -> CurrentUser:
    return CurrentUser(
        id=user_id,
        username=username,
        display_name=username,
        roles=frozenset({"SYSTEM_ADMIN"}),
        permissions=frozenset(ALL_PERMISSION_CODES),
        is_admin=True,
    )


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


async def _project_ids() -> dict[str, int]:
    async with open_bypass_session() as db:
        rows = (
            await db.execute(
                select(Project.code, Project.id).where(
                    Project.code.in_([DEV_CODE, QA_CODE])
                )
            )
        ).all()
    mapping = {str(code): int(pid) for code, pid in rows}
    assert set(mapping) == {DEV_CODE, QA_CODE}
    return mapping


async def _new_case(
    db,
    *,
    project_id: int,
    code: str,
    name: str | None = None,
    **overrides,
) -> TestCase:
    case = TestCase(
        project_id=project_id,
        code=code,
        name=name or code,
        case_type=overrides.pop("case_type", "SINGLE"),
        query=overrides.pop("query", "测试问题"),
        tags=overrides.pop("tags", []),
        request_variables=overrides.pop("request_variables", {}),
        judge_model_ids=overrides.pop("judge_model_ids", []),
        lineage_key=uuid.uuid4().hex,
        **overrides,
    )
    db.add(case)
    await db.flush()
    return case


async def _list(
    *,
    db,
    keyword: str | None = None,
    exec_env_id: int | None = None,
    exec_status: str | None = None,
    sort_by: str = "updated_at",
    sort_dir: str = "desc",
    page_size: int = 200,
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
        exec_env_id=exec_env_id,
        exec_status=exec_status,
        lucky_pass_only=False,
        custom_filters=custom_filters,
        sort_by=sort_by,
        sort_dir=sort_dir,
        page=1,
        page_size=page_size,
        db=db,
    )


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


async def _import(db, user, content: bytes, *, dry_run: bool):
    upload = UploadFile(filename="cases.xlsx", file=BytesIO(content))
    return await import_cases(
        file=upload,
        dry_run=dry_run,
        on_conflict="upsert",
        db=db,
        user=user,
    )


def _edit_sheet(content: bytes, key: str, value) -> bytes:
    workbook = load_workbook(BytesIO(content))
    sheet = workbook.active
    column_index = next(
        index for index, (column_key, _label) in enumerate(EXCEL_COLUMNS, start=1)
        if column_key == key
    )
    sheet.cell(row=2, column=column_index, value=value)
    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


# ---------------------------------------------------------------------- #
# R1-A08 / R1-A09 / R1-A10 / R1-A11 / R1-A13
# ---------------------------------------------------------------------- #
async def test_r1_a08_soft_deleted_custom_field_roundtrip_chain() -> None:
    projects = await _project_ids()
    project_id = projects[DEV_CODE]
    suffix = _suffix()
    key = f"hist_{suffix}"
    user = _user()
    case_ids: list[int] = []
    async with open_bypass_session() as db:
        field = await field_service.create_field_definition(
            db,
            data={"key": key, "label": f"历史字段 {suffix}", "field_type": "TEXT"},
            project_id=project_id,
            operator=user.username,
        )
        field_id = int(field.id)
        try:
            case = await _new_case(
                db,
                project_id=project_id,
                code=f"WP02-A08-{suffix}",
                name="A08 原用例",
                custom_fields={key: "历史值"},
            )
            rollback_case_row = await _new_case(
                db,
                project_id=project_id,
                code=f"WP02-A08-RB-{suffix}",
                name="A08 回滚用例",
                query="v2",
                custom_fields={key: "历史值"},
                current_version=2,
            )
            case_ids.extend([int(case.id), int(rollback_case_row.id)])
            rollback_snapshot = build_snapshot(rollback_case_row)
            rollback_snapshot["query"] = "v1"
            rollback_snapshot["custom_fields"] = {key: "历史值"}
            db.add(
                TestCaseRevision(
                    case_id=rollback_case_row.id,
                    project_id=project_id,
                    version=1,
                    change_type="CREATE",
                    operator=user.username,
                    summary="v1",
                    snapshot=rollback_snapshot,
                )
            )
            await db.commit()
            case_id = int(case.id)
            rollback_id = int(rollback_case_row.id)
            await field_service.delete_field_definition(
                db,
                field_id=field_id,
                project_id=project_id,
                operator=user.username,
            )

            with project_context(project_id, "DEV", bypass_rls=True):
                # 编辑：整份回传未改动的已删除字段历史值允许保留
                updated = await update_case(
                    case_id,
                    CaseUpdate(
                        name="A08 已编辑",
                        custom_fields={key: "历史值"},
                    ),
                    db=db,
                    user=user,
                )
                assert updated.name == "A08 已编辑"
                assert updated.custom_fields[key] == "历史值"

                # 显式变更已删除字段值 -> 422
                with pytest.raises(ValidationError):
                    await update_case(
                        case_id,
                        CaseUpdate(custom_fields={key: "新值"}),
                        db=db,
                        user=user,
                    )
                await db.rollback()

                # 复制：携带历史值创建新用例成功并保留历史值
                copied = await create_case(
                    CaseCreate(
                        code=f"WP02-A08-COPY-{suffix}",
                        name="A08 复制",
                        case_type="SINGLE",
                        query="复制问题",
                        custom_fields={key: "历史值"},
                    ),
                    db=db,
                    user=user,
                )
                case_ids.append(int(copied.id))
                assert copied.custom_fields[key] == "历史值"

                # 回滚：历史快照含已删除字段历史值不报 422
                rolled = await rollback_case(
                    rollback_id,
                    RollbackRequest(version=1),
                    db=db,
                    operator=user.username,
                    user=user,
                )
                assert rolled.query == "v1"
                assert rolled.custom_fields[key] == "历史值"

                # 跨项目合流归一：目标项目未知键丢弃、已删除同键历史值保留
                snapshot = {
                    "custom_fields": {
                        key: "历史值",
                        f"unknown_{suffix}": "drop-me",
                    }
                }
                await case_flow_service._prune_custom_fields_for_target(
                    db,
                    snapshot,
                    project_id=project_id,
                    case_type="SINGLE",
                )
                assert snapshot["custom_fields"] == {key: "历史值"}
        finally:
            if case_ids:
                await db.execute(
                    delete(TestCaseRevision).where(
                        TestCaseRevision.case_id.in_(case_ids)
                    )
                )
                await db.execute(delete(TestCase).where(TestCase.id.in_(case_ids)))
            await db.execute(
                delete(CaseFieldDefinition).where(CaseFieldDefinition.id == field_id)
            )
            await db.commit()


async def test_r1_a09_multi_select_json_array_filter_matches() -> None:
    projects = await _project_ids()
    project_id = projects[DEV_CODE]
    suffix = _suffix()
    key = f"multi_{suffix}"
    async with open_bypass_session() as db:
        field = await field_service.create_field_definition(
            db,
            data={
                "key": key,
                "label": f"多选 {suffix}",
                "field_type": "MULTI_SELECT",
                "options": [
                    {"value": "A", "label": "A"},
                    {"value": "B", "label": "B"},
                ],
            },
            project_id=project_id,
            operator="tester",
        )
        field_id = int(field.id)
        case = await _new_case(
            db,
            project_id=project_id,
            code=f"WP02-A09-{suffix}",
            name=f"A09 {suffix}",
            custom_fields={key: ["A"]},
        )
        await db.commit()
        case_id = int(case.id)
        try:
            with project_context(project_id, "DEV", bypass_rls=True):
                page_array = await _list(
                    db=db,
                    keyword=suffix,
                    custom_filters=json.dumps({key: ["A"]}),
                )
                page_json_text = await _list(
                    db=db,
                    keyword=suffix,
                    custom_filters=json.dumps({key: '["A"]'}),
                )
                page_other = await _list(
                    db=db,
                    keyword=suffix,
                    custom_filters=json.dumps({key: '["B"]'}),
                )
                assert page_array.total == 1
                assert page_json_text.total == 1
                assert page_array.items[0].id == case_id
                assert page_json_text.items[0].id == case_id
                assert page_other.total == 0
        finally:
            await db.execute(delete(TestCase).where(TestCase.id == case_id))
            await db.execute(
                delete(CaseFieldDefinition).where(CaseFieldDefinition.id == field_id)
            )
            await db.commit()


async def test_r1_a10_delete_field_normalizes_saved_views_roundtrip() -> None:
    projects = await _project_ids()
    project_id = projects[DEV_CODE]
    suffix = _suffix()
    key = f"view_{suffix}"
    ref = f"custom:{key}"
    user_id = 1
    view_ids: list[int] = []
    async with open_bypass_session() as db:
        field = await field_service.create_field_definition(
            db,
            data={"key": key, "label": f"视图字段 {suffix}", "field_type": "TEXT"},
            project_id=project_id,
            operator="tester",
        )
        field_id = int(field.id)
        try:
            view = await view_service.create_saved_view(
                db,
                data={
                    "name": f"A10 视图 {suffix}",
                    "scope": "PERSONAL",
                    "config": {
                        "schema_version": 2,
                        "layout": "TABLE",
                        "groupBy": ref,
                        "explorer": {
                            "visible": True,
                            "facetField": ref,
                            "showTags": True,
                        },
                        "searchFields": ["keyword", ref],
                        "presetRules": [{"field": ref, "value": "x"}],
                        "columns": [
                            {"key": "code", "visible": True},
                            {"key": ref, "visible": True},
                        ],
                    },
                },
                user_id=user_id,
                operator="tester",
                can_update_team=True,
                project_id=project_id,
            )
            view_ids.append(int(view.id))
            view_id = int(view.id)
            await db.commit()

            await field_service.delete_field_definition(
                db,
                field_id=field_id,
                project_id=project_id,
                operator="tester",
            )
            db.expire_all()
            stored = await db.get(CaseSavedView, view_id)
            assert stored is not None
            assert stored.config["groupBy"] == ""
            assert stored.config["explorer"]["facetField"] == "case_tier"
            assert stored.config["searchFields"] == ["keyword"]
            assert stored.config["presetRules"] == []
            assert stored.config["columns"] == [
                {"key": "code", "visible": True, "pinned": False}
            ]
            normalized_config = dict(stored.config)

            copied = await view_service.copy_saved_view(
                db,
                view_id=view_id,
                user_id=user_id,
                operator="tester",
                can_update_team=True,
                project_id=project_id,
            )
            view_ids.append(int(copied.id))
            payload = view_service.export_view_payload(copied)
            parsed = view_service.parse_view_payload(payload)
            parsed["name"] = f"A10 导入视图 {suffix}"
            imported = await view_service.create_saved_view(
                db,
                data=parsed,
                user_id=user_id,
                operator="tester",
                can_update_team=True,
                project_id=project_id,
            )
            view_ids.append(int(imported.id))
            updated = await view_service.update_saved_view(
                db,
                view_id=int(imported.id),
                data={"config": payload["config"]},
                user_id=user_id,
                operator="tester",
                can_update_team=True,
                project_id=project_id,
            )
            assert updated.config == normalized_config
        finally:
            if view_ids:
                await db.execute(
                    delete(CaseSavedView).where(CaseSavedView.id.in_(view_ids))
                )
            await db.execute(
                delete(CaseFieldDefinition).where(CaseFieldDefinition.id == field_id)
            )
            await db.commit()


async def test_r1_a11_batch_fields_invalidates_review_and_skips_noop() -> None:
    projects = await _project_ids()
    project_id = projects[DEV_CODE]
    suffix = _suffix()
    key = f"bf_{suffix}"
    user = _user()
    async with open_bypass_session() as db:
        project = await _project_info(db, project_id)
        field = await field_service.create_field_definition(
            db,
            data={
                "key": key,
                "label": f"批量字段 {suffix}",
                "field_type": "SELECT",
                "options": [
                    {"value": "A", "label": "A"},
                    {"value": "B", "label": "B"},
                ],
            },
            project_id=project_id,
            operator=user.username,
        )
        field_id = int(field.id)
        case = await _new_case(
            db,
            project_id=project_id,
            code=f"WP02-A11-{suffix}",
            name="A11 已审用例",
            custom_fields={key: "A"},
            review_status="APPROVED",
            reviewed_by="reviewer",
            dataset_version="v1",
            current_version=1,
        )
        await db.commit()
        case_id = int(case.id)
        try:
            with project_context(project_id, "DEV", bypass_rls=True):
                changed = await batch_fields(
                    BatchFieldsRequest(case_ids=[case_id], custom_fields={key: "B"}),
                    db=db,
                    user=user,
                    project=project,
                )
                assert changed.updated == 1
                row = await db.get(TestCase, case_id)
                assert row is not None
                assert row.review_status == "PENDING"
                assert row.reviewed_by is None
                assert row.dataset_version is None
                assert row.current_version == 2
                revisions = (
                    await db.execute(
                        select(TestCaseRevision).where(
                            TestCaseRevision.case_id == case_id
                        )
                    )
                ).scalars().all()
                assert len(revisions) == 1
                assert revisions[0].version == 2

                noop = await batch_fields(
                    BatchFieldsRequest(case_ids=[case_id], custom_fields={key: "B"}),
                    db=db,
                    user=user,
                    project=project,
                )
                assert noop.updated == 0
                row = await db.get(TestCase, case_id)
                assert row is not None
                assert row.current_version == 2
                revision_count = len(
                    (
                        await db.execute(
                            select(TestCaseRevision).where(
                                TestCaseRevision.case_id == case_id
                            )
                        )
                    ).scalars().all()
                )
                assert revision_count == 1
        finally:
            await db.execute(
                delete(TestCaseRevision).where(TestCaseRevision.case_id == case_id)
            )
            await db.execute(delete(TestCase).where(TestCase.id == case_id))
            await db.execute(
                delete(CaseFieldDefinition).where(CaseFieldDefinition.id == field_id)
            )
            await db.commit()


async def test_r1_a13_rollback_content_change_clears_dataset_version() -> None:
    projects = await _project_ids()
    project_id = projects[DEV_CODE]
    suffix = _suffix()
    user = _user()
    async with open_bypass_session() as db:
        case = await _new_case(
            db,
            project_id=project_id,
            code=f"WP02-A13-{suffix}",
            name="A13 回滚",
            query="v2",
            review_status="APPROVED",
            reviewed_by="reviewer",
            dataset_version="v2",
            current_version=2,
        )
        snapshot = build_snapshot(case)
        snapshot["query"] = "v1"
        db.add(
            TestCaseRevision(
                case_id=case.id,
                project_id=project_id,
                version=1,
                change_type="CREATE",
                operator=user.username,
                summary="v1",
                snapshot=snapshot,
            )
        )
        await db.commit()
        case_id = int(case.id)
        try:
            with project_context(project_id, "DEV", bypass_rls=True):
                rolled = await rollback_case(
                    case_id,
                    RollbackRequest(version=1),
                    db=db,
                    operator=user.username,
                    user=user,
                )
                assert rolled.query == "v1"
                assert rolled.review_status == "PENDING"
                assert rolled.dataset_version is None
                latest = (
                    await db.execute(
                        select(TestCaseRevision)
                        .where(TestCaseRevision.case_id == case_id)
                        .order_by(TestCaseRevision.version.desc())
                    )
                ).scalars().first()
                assert latest is not None
                assert latest.version == 3
                assert latest.summary is not None
                assert "内容变更，评审结论自动退回待评审" in latest.summary
        finally:
            await db.execute(
                delete(TestCaseRevision).where(TestCaseRevision.case_id == case_id)
            )
            await db.execute(delete(TestCase).where(TestCase.id == case_id))
            await db.commit()


# ---------------------------------------------------------------------- #
# R1-A12 / R1-D05
# ---------------------------------------------------------------------- #
async def test_r1_a12_a_d05_import_upsert_diff_and_case_type_guard() -> None:
    projects = await _project_ids()
    project_id = projects[DEV_CODE]
    suffix = _suffix()
    key = f"io_{suffix}"
    user = _user()
    async with open_bypass_session() as db:
        field = await field_service.create_field_definition(
            db,
            data={"key": key, "label": f"导入字段 {suffix}", "field_type": "TEXT"},
            project_id=project_id,
            operator=user.username,
        )
        field_id = int(field.id)
        case = await _new_case(
            db,
            project_id=project_id,
            code=f"WP02-A12-{suffix}",
            name="A12 原用例",
            query="原问题",
            tags=["alpha", "beta"],
            custom_fields={key: "值1"},
            current_version=1,
        )
        await db.commit()
        case_id = int(case.id)
        try:
            with project_context(project_id, "DEV", bypass_rls=True):
                exported = await _export_ids(db, [case_id])

                preview_same = await _import(db, user, exported, dry_run=True)
                real_same = await _import(db, user, exported, dry_run=False)
                for result in (preview_same, real_same):
                    assert result.total == 1
                    assert result.updated == 0
                    assert result.created == 0
                    assert result.skipped == 1
                    assert result.failed == 0
                row = await db.get(TestCase, case_id)
                assert row is not None
                assert row.current_version == 1
                revisions = (
                    await db.execute(
                        select(TestCaseRevision).where(
                            TestCaseRevision.case_id == case_id
                        )
                    )
                ).scalars().all()
                assert revisions == []

                modified = _edit_sheet(exported, "name", "A12 导入改名")
                preview_changed = await _import(db, user, modified, dry_run=True)
                assert preview_changed.updated == 1
                assert preview_changed.skipped == 0
                real_changed = await _import(db, user, modified, dry_run=False)
                assert real_changed.updated == 1
                row = await db.get(TestCase, case_id)
                assert row is not None
                assert row.name == "A12 导入改名"
                assert row.current_version == 2
                revisions = (
                    await db.execute(
                        select(TestCaseRevision).where(
                            TestCaseRevision.case_id == case_id
                        )
                    )
                ).scalars().all()
                assert len(revisions) == 1
                assert revisions[0].version == 2

                # R1-D05：upsert 修改 case_type 显式失败，dry-run 与正式导入一致
                wrong_type = _edit_sheet(
                    modified, "case_type", "STATIC_MULTI"
                )
                preview_failed = await _import(db, user, wrong_type, dry_run=True)
                real_failed = await _import(db, user, wrong_type, dry_run=False)
                for result in (preview_failed, real_failed):
                    assert result.total == 1
                    assert result.updated == 0
                    assert result.failed == 1
                    assert result.items[0].action == "failed"
                    assert (
                        "用例类型创建后不可变更，请复制为新用例"
                        in result.errors[0].message
                    )
                row = await db.get(TestCase, case_id)
                assert row is not None
                assert row.case_type == "SINGLE"
                assert row.current_version == 2
        finally:
            await db.execute(
                delete(TestCaseRevision).where(TestCaseRevision.case_id == case_id)
            )
            await db.execute(delete(TestCase).where(TestCase.id == case_id))
            await db.execute(
                delete(CaseFieldDefinition).where(CaseFieldDefinition.id == field_id)
            )
            await db.commit()


# ---------------------------------------------------------------------- #
# R1-A14 / R1-A16
# ---------------------------------------------------------------------- #
async def test_r1_a14_qa_to_dev_create_prunes_custom_fields() -> None:
    projects = await _project_ids()
    dev_id = projects[DEV_CODE]
    qa_id = projects[QA_CODE]
    suffix = _suffix()
    deleted_key = f"dev_deleted_{suffix}"
    unknown_key = f"qa_only_{suffix}"
    reviewer = _user(username="wp02-reviewer")
    approval_id: int | None = None
    target_case_id: int | None = None
    field_id: int | None = None
    async with open_bypass_session() as db:
        field = await field_service.create_field_definition(
            db,
            data={
                "key": deleted_key,
                "label": f"DEV 已删字段 {suffix}",
                "field_type": "TEXT",
            },
            project_id=dev_id,
            operator=reviewer.username,
        )
        field_id = int(field.id)
        await field_service.delete_field_definition(
            db,
            field_id=field_id,
            project_id=dev_id,
            operator=reviewer.username,
        )
        source = await db.get(Project, qa_id)
        target = await db.get(Project, dev_id)
        assert source is not None and target is not None
        snapshot = {
            "code": f"WP02-A14-{suffix}",
            "name": "A14 合入",
            "case_type": "SINGLE",
            "status": "ACTIVE",
            "query": "合入问题",
            "custom_fields": {
                deleted_key: "历史值",
                unknown_key: "应丢弃",
            },
        }
        promotion = case_flow_service._new_flow_approval(
            source=source,
            target=target,
            direction="QA_TO_DEV",
            source_case_id=None,
            source_candidate_id=None,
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
            title=f"坏例转交开发 · {suffix}",
            summary="A14",
        )
        db.add(promotion)
        await db.commit()
        approval_id = int(promotion.id)
        try:
            outcome = await case_flow_service._approve_qa_to_dev(
                db,
                promotion,
                reviewer=reviewer,
                comment="合入 DEV",
            )
            target_case_id = int(outcome.target_case_id or 0)
            assert target_case_id
            target_case = await db.get(TestCase, target_case_id)
            assert target_case is not None
            assert target_case.project_id == dev_id
            assert target_case.custom_fields == {deleted_key: "历史值"}
        finally:
            if target_case_id:
                await db.execute(
                    delete(TestCaseRevision).where(
                        TestCaseRevision.case_id == target_case_id
                    )
                )
                await db.execute(delete(TestCase).where(TestCase.id == target_case_id))
            if approval_id:
                await db.execute(
                    delete(ApprovalRequest).where(ApprovalRequest.id == approval_id)
                )
            if field_id:
                await db.execute(
                    delete(CaseFieldDefinition).where(
                        CaseFieldDefinition.id == field_id
                    )
                )
            await db.commit()


async def test_r1_a16_promoted_candidate_rejected_and_handlers_guard() -> None:
    projects = await _project_ids()
    qa_id = projects[QA_CODE]
    dev_id = projects[DEV_CODE]
    suffix = _suffix()
    candidate_ids: list[int] = []
    case_ids: list[int] = []
    async with open_bypass_session() as db:
        # 已转正候选（status=PROMOTED）再次转交 -> 409
        promoted = CaseCandidate(
            project_id=qa_id,
            source="TRACE",
            raw_question="已转正候选",
            draft={"query": "q"},
            status="PROMOTED",
        )
        # promoted_case_id 非空但状态异常也拒绝再次转交
        promoted_with_case = CaseCandidate(
            project_id=qa_id,
            source="TRACE",
            raw_question="已关联用例候选",
            draft={"query": "q"},
            status="NEW",
        )
        db.add_all([promoted, promoted_with_case])
        await db.flush()
        candidate_ids.extend([int(promoted.id), int(promoted_with_case.id)])
        target_case = await _new_case(
            db,
            project_id=dev_id,
            code=f"WP02-A16-{suffix}",
            name="A16 目标用例",
        )
        case_ids.append(int(target_case.id))
        promoted_with_case.promoted_case_id = int(target_case.id)
        await db.commit()

        reviewer = _user()
        for candidate in (promoted, promoted_with_case):
            with pytest.raises(ConflictError):
                await case_flow_service.transfer_candidate_to_dev(
                    int(candidate.id),
                    operator=reviewer,
                    note="重复转交",
                )
            row = await db.get(CaseCandidate, int(candidate.id))
            assert row is not None
            assert row.status == candidate.status
        assert promoted.status == "PROMOTED"
        assert promoted_with_case.status == "NEW"

        # on_reject / on_withdraw 对 promoted_case_id 非空候选一致保持状态
        handler = CaseFlowHandler()
        guard_candidate = CaseCandidate(
            project_id=qa_id,
            source="TRACE",
            raw_question="守卫候选",
            draft={"query": "q"},
            status="NEW",
            promoted_case_id=int(target_case.id),
        )
        db.add(guard_candidate)
        await db.flush()
        candidate_ids.append(int(guard_candidate.id))
        approval = SimpleNamespace(
            id=0,
            source_candidate_id=int(guard_candidate.id),
            resource_type="case_candidate",
            source_domain_id=None,
        )
        await handler.on_reject(db, approval, reviewer=reviewer)
        await handler.on_withdraw(db, approval, operator=reviewer)
        row = await db.get(CaseCandidate, int(guard_candidate.id))
        assert row is not None
        assert row.status == "NEW"
        await db.rollback()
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


# ---------------------------------------------------------------------- #
# R1-A17 / R1-D04
# ---------------------------------------------------------------------- #
async def test_r1_a17_exec_status_sort_and_r1_d04_env_facets() -> None:
    projects = await _project_ids()
    project_id = projects[DEV_CODE]
    suffix = _suffix()
    case_ids: dict[str, int] = {}
    env_id: int | None = None
    async with open_bypass_session() as db:
        project = await _project_info(db, project_id)
        with project_context(project_id, "DEV", bypass_rls=True):
            baseline = await get_case_facets(
                facet_field="exec_status", db=db, project=project
            )
        baseline_counts = {item.value: item.count for item in baseline.items}

        env = Environment(
            project_id=project_id,
            code=f"wp02-env-{suffix}",
            name=f"WP02 环境 {suffix}",
            base_url="http://127.0.0.1:9",
        )
        db.add(env)
        await db.flush()
        env_id = int(env.id)

        status_defs = {
            "NEVER": None,
            "PASS": {
                "last_execution_id": 1,
                "last_status": "PASSED",
                "last_pass_flag": True,
                "flaky_score": 0.0,
            },
            "FAIL": {
                "last_execution_id": 2,
                "last_status": "FAILED",
                "last_pass_flag": False,
                "flaky_score": 0.0,
            },
            "ERROR": {
                "last_execution_id": 3,
                "last_status": "ERROR",
                "last_pass_flag": False,
                "flaky_score": 0.0,
            },
            "FLAKY": {
                "last_execution_id": 4,
                "last_status": "PASSED",
                "last_pass_flag": True,
                "flaky_score": 0.5,
            },
        }
        for label, stat_values in status_defs.items():
            case = await _new_case(
                db,
                project_id=project_id,
                code=f"WP02-A17-{suffix}-{label}",
                name=f"A17 {suffix} {label}",
            )
            case_ids[label] = int(case.id)
            if stat_values is not None:
                db.add(
                    CaseExecutionStat(
                        project_id=project_id,
                        case_id=case.id,
                        env_scope_key=0,
                        sample_count_20=1,
                        fail_streak=0,
                        trend=[],
                        **stat_values,
                    )
                )
        # 环境口径：PASS 用例在专属环境为 ERROR；FAIL 用例在专属环境为 PASS
        db.add(
            CaseExecutionStat(
                project_id=project_id,
                case_id=case_ids["PASS"],
                environment_id=env_id,
                env_scope_key=env_id,
                last_execution_id=11,
                last_status="ERROR",
                last_pass_flag=False,
                flaky_score=0.0,
                sample_count_20=1,
                fail_streak=0,
                trend=[],
            )
        )
        db.add(
            CaseExecutionStat(
                project_id=project_id,
                case_id=case_ids["FAIL"],
                environment_id=env_id,
                env_scope_key=env_id,
                last_execution_id=12,
                last_status="PASSED",
                last_pass_flag=True,
                flaky_score=0.0,
                sample_count_20=1,
                fail_streak=0,
                trend=[],
            )
        )
        await db.commit()
        try:
            with project_context(project_id, "DEV", bypass_rls=True):
                asc = await _list(
                    db=db,
                    keyword=f"A17 {suffix}",
                    sort_by="exec_status",
                    sort_dir="asc",
                )
                desc = await _list(
                    db=db,
                    keyword=f"A17 {suffix}",
                    sort_by="exec_status",
                    sort_dir="desc",
                )
                asc_labels = [item.code.rsplit("-", 1)[1] for item in asc.items]
                desc_labels = [item.code.rsplit("-", 1)[1] for item in desc.items]
                assert asc_labels == ["NEVER", "ERROR", "FAIL", "FLAKY", "PASS"]
                assert desc_labels == [
                    "PASS",
                    "FLAKY",
                    "FAIL",
                    "ERROR",
                    "NEVER",
                ]

                for label, case_id in case_ids.items():
                    filtered = await _list(
                        db=db,
                        keyword=f"A17 {suffix}",
                        exec_status=label,
                    )
                    assert filtered.total == 1
                    assert filtered.items[0].id == case_id

                facet_after = await get_case_facets(
                    facet_field="exec_status", db=db, project=project
                )
                after_counts = {
                    item.value: item.count for item in facet_after.items
                }
                for label in status_defs:
                    assert after_counts.get(label, 0) == baseline_counts.get(label, 0) + 1
                assert set(after_counts) <= {
                    "PASS",
                    "FAIL",
                    "FLAKY",
                    "NEVER",
                    "ERROR",
                }

                # R1-D04：exec_env_id 聚合对应 env_scope_key
                env_facets = await get_case_facets(
                    facet_field="exec_status",
                    exec_env_id=env_id,
                    db=db,
                    project=project,
                )
                env_counts = {item.value: item.count for item in env_facets.items}
                assert env_counts.get("PASS", 0) == 1
                assert env_counts.get("ERROR", 0) == 1
                assert env_counts.get("FAIL", 0) == 0
                assert env_counts.get("FLAKY", 0) == 0
                assert env_counts.get("NEVER", 0) == env_facets.total - 2

                env_error_list = await _list(
                    db=db,
                    exec_env_id=env_id,
                    exec_status="ERROR",
                )
                assert [item.id for item in env_error_list.items] == [
                    case_ids["PASS"]
                ]
        finally:
            if case_ids:
                await db.execute(
                    delete(CaseExecutionStat).where(
                        CaseExecutionStat.case_id.in_(list(case_ids.values()))
                    )
                )
                await db.execute(
                    delete(TestCase).where(
                        TestCase.id.in_(list(case_ids.values()))
                    )
                )
            if env_id:
                await db.execute(delete(Environment).where(Environment.id == env_id))
            await db.commit()


# ---------------------------------------------------------------------- #
# R1-A15 冷盘 Trace 帧头降级
# ---------------------------------------------------------------------- #
async def test_r1_a15_frame_size_fallback_handles_corrupt_and_unknown() -> None:
    # 损坏帧头：不得引用不存在的 zstd.ZSTD_CONTENTSIZE_UNKNOWN
    assert TraceFileStore._frame_size_or_fallback(b"\x28\xb5\x2f\xfd", 100) == 1000

    # 无 content size 帧（frame_content_size 返回 -1）按压缩比估算
    raw = b'{"turns":{}}'
    no_size_frame = zstd.ZstdCompressor(write_content_size=False).compress(raw)
    assert (
        TraceFileStore._frame_size_or_fallback(
            no_size_frame[: TraceFileStore._FRAME_HEAD_BYTES],
            len(no_size_frame),
        )
        == len(no_size_frame) * TraceFileStore._UNKNOWN_SIZE_RATIO
    )

    # 正常帧返回真实解压大小
    normal_frame = zstd.ZstdCompressor().compress(raw)
    assert (
        TraceFileStore._frame_size_or_fallback(
            normal_frame[: TraceFileStore._FRAME_HEAD_BYTES],
            len(normal_frame),
        )
        == len(raw)
    )


async def test_r1_a15_corrupt_cold_trace_does_not_break_refresh_check() -> None:
    project_id = 930_002
    ref = await trace_store.write_turn_payload(
        project_id=project_id,
        execution_id=930_002,
        task_id=None,
        turn_index=1,
        payload={"turns": {"1": {"final_answer": "ok"}}},
    )
    try:
        path = trace_store._resolve(ref.ref, project_id)
        path.write_bytes(b"\x28\xb5\x2f\xfd")
        size = await trace_store.estimate_decompressed_size(
            project_id=project_id, ref=ref.ref
        )
        assert size is not None and size > 0
        reason = await telemetry_refresh_block_reason(
            project_id=project_id, trace_ref=ref.ref
        )
        assert reason == TRACE_CORRUPT_REASON
    finally:
        await trace_store.delete_execution_trace(project_id=project_id, ref=ref.ref)
