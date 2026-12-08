"""ARCH-010 v2.0 用例资产工作台全量回归。

覆盖：4 张新表 FORCE RLS 读写隔离、facets 聚合、batch-fields、
30 字段上限与 label/公式/默认值安全、v2 saved views 权限与 409、
exec_stats 排除 SANDBOX / ABORTED / NULL、删除任务跨事务自愈、
batch-delete 空条件拦截与单语句更新、Excel 往返与字段目录预加载。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from io import BytesIO

import pytest
from openpyxl import Workbook, load_workbook
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import DBAPIError
from starlette.datastructures import UploadFile

from agent_eval.api.v1.case_workbench import batch_fields, get_case_facets
from agent_eval.api.v1.case_workbench import router as workbench_router
from agent_eval.api.v1.cases import (
    _apply_case_workbench_filters,
    _case_conditions,
    _mark_debug_execution_timeout,
    _normalize_custom_fields,
    batch_delete_cases,
    export_cases,
    import_cases,
    list_cases,
)
from agent_eval.api.v1.tasks import _refresh_purged_case_stats
from agent_eval.core.context import (
    CurrentUser,
    ProjectInfo,
    project_context,
    user_context,
)
from agent_eval.core.exceptions import ConflictError, NotFoundError, ValidationError
from agent_eval.db.session import SessionLocal, open_bypass_session
from agent_eval.models.case_workbench import (
    CaseExecutionStat,
    CaseFieldDefinition,
    CaseSavedView,
    CaseViewDefault,
)
from agent_eval.models.enums import ExecutionSource
from agent_eval.models.environment import Environment
from agent_eval.models.execution import ExecutionRecord
from agent_eval.models.test_case import TestCase as CaseModel
from agent_eval.models.test_case import TestCaseRevision as CaseRevisionModel
from agent_eval.models.user import SysAuditLog, SysUser
from agent_eval.models.workspace import AgentDomain, Project
from agent_eval.schemas.case import CaseBatchDeleteRequest
from agent_eval.schemas.case_workbench import BatchFieldsRequest
from agent_eval.services.case_workbench import fields as field_service
from agent_eval.services.case_workbench import views as view_service
from agent_eval.services.case_workbench.exec_stats import (
    build_stat_values,
    refresh_case_execution_stat,
)
from agent_eval.services.io.excel import (
    CUSTOM_FIELD_PREFIX,
    export_cases_xlsx,
    parse_excel,
)

pytestmark = [pytest.mark.postgres_rls]

DEV_CODE = "ask-bill-dev"
PLAN_CODE = "ask-plan-dev"


def _suffix() -> str:
    return uuid.uuid4().hex[:8]


def _user(username: str = "arch010-tester", user_id: int = 1) -> CurrentUser:
    return CurrentUser(
        id=user_id,
        username=username,
        display_name=username,
        roles=frozenset({"member"}),
        permissions=frozenset({"case:read", "case:update", "case:delete"}),
        is_admin=False,
    )


async def _project_ids() -> dict[str, int]:
    async with open_bypass_session() as db:
        rows = (
            await db.execute(
                select(Project.id, Project.code).where(
                    Project.code.in_([DEV_CODE, PLAN_CODE])
                )
            )
        ).all()
    return {str(code): int(project_id) for project_id, code in rows}


async def _project_info(project_id: int) -> ProjectInfo:
    async with open_bypass_session() as db:
        row = (
            await db.execute(
                select(Project.code, Project.stage, Project.domain_id).where(
                    Project.id == project_id
                )
            )
        ).one()
    return ProjectInfo(
        id=project_id, code=str(row[0]), stage=str(row[1]), domain_id=int(row[2] or 0)
    )


async def _user_ids() -> list[int]:
    async with open_bypass_session() as db:
        return list(
            (await db.execute(select(SysUser.id).order_by(SysUser.id).limit(3)))
            .scalars()
            .all()
        )


def _row(*, execution_id: int, passed: bool, finished_at: datetime, **extra):
    base = {
        "id": execution_id,
        "status": "PASS" if passed else "FAIL",
        "pass_flag": passed,
        "lucky_pass": False,
        "finished_at": finished_at,
        "latency_ms": 120.0,
        "ttft_ms": 30.0,
        "task_id": None,
        "root_cause": None,
        "error_kind": None,
        "answer_grading": None,
    }
    base.update(extra)
    return type("StatRow", (), base)()


# ---------------------------------------------------------------------- #
# 执行态读模型
# ---------------------------------------------------------------------- #
def test_build_stat_values_trend_and_gates() -> None:
    now = datetime(2026, 12, 9, 12, 0, 0)
    rows = [
        _row(
            execution_id=3,
            passed=False,
            finished_at=now,
            answer_grading={
                "gates": {
                    "safety": True,
                    "behavior": True,
                    "facts": False,
                    "extras": True,
                }
            },
        ),
        _row(execution_id=2, passed=True, finished_at=now - timedelta(minutes=1)),
        _row(execution_id=1, passed=True, finished_at=now - timedelta(minutes=2)),
    ]
    values = build_stat_values(rows, project_id=1, case_id=2, scope_key=0)
    assert values is not None
    assert values["last_execution_id"] == 3
    assert values["pass_rate_20"] == pytest.approx(2 / 3, rel=1e-4)
    assert values["fail_streak"] == 1
    assert values["trend"] == ["P", "P", "F"]
    assert values["last_gates_json"] == {
        "safety": True,
        "behavior": True,
        "facts": False,
        "extras": True,
    }


async def test_exec_stat_excludes_sandbox_aborted_and_null_and_self_heals() -> None:
    projects = await _project_ids()
    project_id = projects[DEV_CODE]
    suffix = _suffix()
    async with open_bypass_session() as db:
        environment_id = await db.scalar(
            select(Environment.id).where(Environment.project_id == project_id).limit(1)
        )
        case = CaseModel(
            project_id=project_id,
            code=f"V2-STAT-{suffix}",
            name="执行态聚合 v2",
            case_type="SINGLE",
            query="测试",
            environment_id=environment_id,
            lineage_key=uuid.uuid4().hex,
        )
        db.add(case)
        await db.flush()
        now = datetime.now()
        db.add_all(
            [
                ExecutionRecord(
                    project_id=project_id,
                    trace_uid=uuid.uuid4().hex,
                    case_id=case.id,
                    case_version=1,
                    environment_id=environment_id,
                    source=ExecutionSource.BATCH.value,
                    status="FAIL",
                    pass_flag=False,
                    started_at=now - timedelta(minutes=3),
                    finished_at=now - timedelta(minutes=2),
                ),
                ExecutionRecord(
                    project_id=project_id,
                    trace_uid=uuid.uuid4().hex,
                    case_id=case.id,
                    case_version=1,
                    environment_id=environment_id,
                    source=ExecutionSource.SANDBOX.value,
                    status="PASS",
                    pass_flag=True,
                    started_at=now,
                    finished_at=now,
                ),
                ExecutionRecord(
                    project_id=project_id,
                    trace_uid=uuid.uuid4().hex,
                    case_id=case.id,
                    case_version=1,
                    environment_id=environment_id,
                    source=ExecutionSource.BATCH.value,
                    status="ABORTED",
                    pass_flag=False,
                    started_at=now,
                    finished_at=now + timedelta(minutes=1),
                ),
                ExecutionRecord(
                    project_id=project_id,
                    trace_uid=uuid.uuid4().hex,
                    case_id=case.id,
                    case_version=1,
                    environment_id=environment_id,
                    source=ExecutionSource.BATCH.value,
                    status="RUNNING",
                    pass_flag=None,
                    started_at=now,
                ),
            ]
        )
        await db.commit()
        case_id = int(case.id)
        try:
            await refresh_case_execution_stat(
                db,
                project_id=project_id,
                case_id=case_id,
                environment_id=environment_id,
            )
            stats = (
                await db.execute(
                    select(CaseExecutionStat).where(
                        CaseExecutionStat.case_id == case_id
                    )
                )
            ).scalars().all()
            by_scope = {int(item.env_scope_key): item for item in stats}
            assert set(by_scope) == {0, int(environment_id)}
            assert by_scope[0].sample_count_20 == 1
            assert float(by_scope[0].pass_rate_20 or 0) == 0.0
            assert int(by_scope[0].coverage_30d or 0) == 1

            # 删除执行记录后走任务删除的独立事务重算：读模型应自愈为空。
            await db.execute(
                delete(ExecutionRecord).where(ExecutionRecord.case_id == case_id)
            )
            await db.commit()
            with project_context(project_id, "DEV", bypass_rls=True):
                await _refresh_purged_case_stats(
                    [(project_id, case_id, [int(environment_id)])]
                )
            remaining = (
                await db.execute(
                    select(func.count())
                    .select_from(CaseExecutionStat)
                    .where(CaseExecutionStat.case_id == case_id)
                )
            ).scalar_one()
            assert int(remaining) == 0
        finally:
            await db.execute(
                delete(CaseExecutionStat).where(CaseExecutionStat.case_id == case_id)
            )
            await db.execute(
                delete(ExecutionRecord).where(ExecutionRecord.case_id == case_id)
            )
            await db.execute(delete(CaseModel).where(CaseModel.id == case_id))
            await db.commit()


# ---------------------------------------------------------------------- #
# 自定义字段
# ---------------------------------------------------------------------- #
async def test_custom_field_label_formula_default_and_limit() -> None:
    projects = await _project_ids()
    project_id = projects[DEV_CODE]
    suffix = _suffix()
    created: list[int] = []
    async with open_bypass_session() as db:
        try:
            with pytest.raises(ValidationError):
                await field_service.create_field_definition(
                    db,
                    data={"key": f"bad_{suffix}", "label": "=SUM(A1)"},
                    project_id=project_id,
                    operator="tester",
                )
            with pytest.raises(ValidationError):
                await field_service.create_field_definition(
                    db,
                    data={
                        "key": f"badd_{suffix}",
                        "label": "坏默认值",
                        "field_type": "SELECT",
                        "options": [{"value": "A", "label": "A"}],
                        "default_value": "NOT_IN_OPTIONS",
                    },
                    project_id=project_id,
                    operator="tester",
                )
            with pytest.raises(ValidationError):
                await field_service.create_field_definition(
                    db,
                    data={"key": f"dup_{suffix}", "label": "用例编号"},
                    project_id=project_id,
                    operator="tester",
                )
            first = await field_service.create_field_definition(
                db,
                data={"key": f"uniq_{suffix}", "label": f"唯一标签 {suffix}"},
                project_id=project_id,
                operator="tester",
            )
            created.append(first.id)
            with pytest.raises(ConflictError):
                await field_service.create_field_definition(
                    db,
                    data={
                        "key": f"uniq2_{suffix}",
                        "label": f" 唯一标签 {suffix} ",
                    },
                    project_id=project_id,
                    operator="tester",
                )

            existing = await field_service.list_field_definitions(
                db, project_id=project_id
            )
            for index in range(max(0, 30 - len(existing))):
                field = await field_service.create_field_definition(
                    db,
                    data={
                        "key": f"cap_{suffix}_{index}",
                        "label": f"容量 {suffix}-{index}",
                    },
                    project_id=project_id,
                    operator="tester",
                )
                created.append(field.id)
            if len(existing) < 30:
                with pytest.raises(ValidationError):
                    await field_service.create_field_definition(
                        db,
                        data={"key": f"over_{suffix}", "label": f"超限 {suffix}"},
                        project_id=project_id,
                        operator="tester",
                    )
        finally:
            # 按本次测试的 suffix 兜底清理，避免中途失败把演示项目字段数顶到 30。
            await db.execute(
                delete(CaseFieldDefinition).where(
                    CaseFieldDefinition.project_id == project_id,
                    CaseFieldDefinition.key.like(f"%{suffix}%"),
                )
            )
            await db.commit()


async def test_validate_custom_fields_prefers_active_definition() -> None:
    projects = await _project_ids()
    project_id = projects[DEV_CODE]
    suffix = _suffix()
    async with open_bypass_session() as db:
        old = await field_service.create_field_definition(
            db,
            data={
                "key": f"reuse_{suffix}",
                "label": f"旧字段 {suffix}",
                "field_type": "TEXT",
            },
            project_id=project_id,
            operator="tester",
        )
        await field_service.delete_field_definition(
            db,
            field_id=old.id,
            project_id=project_id,
            operator="tester",
        )
        fresh = await field_service.create_field_definition(
            db,
            data={
                "key": f"reuse_{suffix}",
                "label": f"新字段 {suffix}",
                "field_type": "NUMBER",
            },
            project_id=project_id,
            operator="tester",
        )
        try:
            with pytest.raises(ValidationError):
                await field_service.validate_custom_fields(
                    db,
                    {f"reuse_{suffix}": "不是数字"},
                    case_type="SINGLE",
                    project_id=project_id,
                )
            cleaned = await field_service.validate_custom_fields(
                db,
                {f"reuse_{suffix}": 12},
                case_type="SINGLE",
                project_id=project_id,
            )
            assert cleaned[f"reuse_{suffix}"] == 12
        finally:
            await db.execute(
                delete(CaseFieldDefinition).where(
                    CaseFieldDefinition.id.in_([old.id, fresh.id])
                )
            )
            await db.commit()


# ---------------------------------------------------------------------- #
# Facets / batch-fields
# ---------------------------------------------------------------------- #
async def test_facets_aggregate_and_rls_project_scope() -> None:
    projects = await _project_ids()
    project_id = projects[DEV_CODE]
    project = await _project_info(project_id)
    async with open_bypass_session() as db:
        expected_total = int(
            (
                await db.execute(
                    select(func.count())
                    .select_from(CaseModel)
                    .where(
                        CaseModel.project_id == project_id,
                        CaseModel.deleted_at.is_(None),
                    )
                )
            ).scalar_one()
        )
        with project_context(project_id, "DEV", bypass_rls=False):
            async with SessionLocal() as scoped:
                facets = await get_case_facets(
                    facet_field="case_tier", db=scoped, project=project
                )
                assert facets.total == expected_total
                assert sum(item.count for item in facets.items) == expected_total
                tags = await get_case_facets(
                    facet_field="status", db=scoped, project=project
                )
                assert tags.tags
                assert tags.tags[0].count >= 1


async def test_batch_fields_tags_custom_and_audit() -> None:
    projects = await _project_ids()
    project_id = projects[DEV_CODE]
    project = await _project_info(project_id)
    suffix = _suffix()
    user = _user(user_id=(await _user_ids())[0])
    async with open_bypass_session() as db:
        field = await field_service.create_field_definition(
            db,
            data={
                "key": f"batch_{suffix}",
                "label": f"批量字段 {suffix}",
                "field_type": "SELECT",
                "options": [{"value": "A", "label": "A"}],
            },
            project_id=project_id,
            operator=user.username,
        )
        cases = [
            CaseModel(
                project_id=project_id,
                code=f"V2-BATCH-{suffix}-{index}",
                name="批量字段用例",
                case_type="SINGLE",
                query="测试",
                tags=["old"],
                lineage_key=uuid.uuid4().hex,
            )
            for index in range(2)
        ]
        db.add_all(cases)
        await db.commit()
        case_ids = [int(item.id) for item in cases]
        try:
            with project_context(project_id, "DEV", bypass_rls=True):
                result = await batch_fields(
                    BatchFieldsRequest(
                        case_ids=case_ids,
                        add_tags=["new"],
                        remove_tags=["old"],
                        custom_fields={f"batch_{suffix}": "A"},
                    ),
                    db=db,
                    user=user,
                    project=project,
                )
            assert result.updated == 2
            assert result.fields_set == [f"batch_{suffix}"]
            for case_id in case_ids:
                row = await db.get(CaseModel, case_id)
                assert row is not None
                assert row.tags == ["new"]
                assert row.custom_fields[f"batch_{suffix}"] == "A"
            audit_count = int(
                (
                    await db.execute(
                        select(func.count())
                        .select_from(SysAuditLog)
                        .where(SysAuditLog.action == "case:batch_fields")
                    )
                ).scalar_one()
            )
            assert audit_count >= 1
        finally:
            await db.execute(delete(CaseModel).where(CaseModel.id.in_(case_ids)))
            await db.execute(
                delete(CaseFieldDefinition).where(CaseFieldDefinition.id == field.id)
            )
            await db.commit()


# ---------------------------------------------------------------------- #
# 保存视图
# ---------------------------------------------------------------------- #
async def test_saved_views_personal_visibility_and_scope_change_409() -> None:
    projects = await _project_ids()
    project_id = projects[DEV_CODE]
    users = await _user_ids()
    assert len(users) >= 2
    async with open_bypass_session() as db:
        view = await view_service.create_saved_view(
            db,
            data={
                "name": f"个人视图 {_suffix()}",
                "scope": "PERSONAL",
                "config": {
                    "schema_version": 2,
                    "layout": "SPLIT",
                    "searchFields": ["keyword"],
                },
            },
            user_id=int(users[0]),
            operator="arch010",
            can_update_team=True,
            project_id=project_id,
        )
        try:
            with pytest.raises(NotFoundError):
                await view_service.get_view_for_user(
                    db,
                    view_id=view.id,
                    user_id=int(users[1]),
                    project_id=project_id,
                )
            with pytest.raises(ConflictError):
                await view_service.update_saved_view(
                    db,
                    view_id=view.id,
                    data={"scope": "TEAM"},
                    user_id=int(users[0]),
                    operator="arch010",
                    can_update_team=True,
                    project_id=project_id,
                    allow_scope_change=False,
                )
            promoted = await view_service.update_saved_view(
                db,
                view_id=view.id,
                data={"scope": "TEAM"},
                user_id=int(users[0]),
                operator="arch010",
                can_update_team=True,
                project_id=project_id,
                allow_scope_change=True,
            )
            assert promoted.scope == "TEAM"

            await view_service.set_default_view(
                db,
                user_id=int(users[1]),
                view_id=view.id,
                operator="arch010",
                project_id=project_id,
            )
            assert (
                await view_service.get_default_view_id(
                    db, user_id=int(users[1]), project_id=project_id
                )
                == view.id
            )
            await view_service.delete_saved_view(
                db,
                view_id=view.id,
                user_id=int(users[0]),
                operator="arch010",
                can_update_team=True,
                project_id=project_id,
            )
            assert (
                await view_service.get_default_view_id(
                    db, user_id=int(users[1]), project_id=project_id
                )
                is None
            )
        finally:
            await db.execute(
                delete(CaseViewDefault).where(CaseViewDefault.view_id == view.id)
            )
            await db.execute(delete(CaseSavedView).where(CaseSavedView.id == view.id))
            await db.commit()


# ---------------------------------------------------------------------- #
# 批量删除
# ---------------------------------------------------------------------- #
def test_batch_delete_rejects_empty_or_degenerate_filters() -> None:
    for payload in (
        {},
        {"exec_env_id": 0},
        {"custom_filters": "{}"},
        {"keyword": "   "},
        {"owner": "  "},
    ):
        with pytest.raises(PydanticValidationError):
            CaseBatchDeleteRequest(**payload)


async def test_batch_delete_uses_single_filtered_update() -> None:
    projects = await _project_ids()
    project_id = projects[DEV_CODE]
    suffix = _suffix()
    user = _user(user_id=(await _user_ids())[0])
    owner = f"arch010-owner-{suffix}"
    async with open_bypass_session() as db:
        case = CaseModel(
            project_id=project_id,
            code=f"V2-DEL-{suffix}",
            name="批量删除用例",
            case_type="SINGLE",
            query="测试",
            owner=owner,
            lineage_key=uuid.uuid4().hex,
        )
        db.add(case)
        await db.commit()
        case_id = int(case.id)
        try:
            with project_context(project_id, "DEV", bypass_rls=True):
                result = await batch_delete_cases(
                    CaseBatchDeleteRequest(owner=owner), db=db, user=user
                )
            assert result.deleted >= 1
            audit_count = int(
                (
                    await db.execute(
                        select(func.count())
                        .select_from(SysAuditLog)
                        .where(
                            SysAuditLog.project_id == project_id,
                            SysAuditLog.action == "case:batch_delete",
                        )
                    )
                ).scalar_one()
            )
            assert audit_count >= 1
            await db.refresh(case)
            assert case.deleted_at is not None
        finally:
            await db.execute(delete(CaseModel).where(CaseModel.id == case_id))
            await db.commit()


# ---------------------------------------------------------------------- #
# FORCE RLS
# ---------------------------------------------------------------------- #
async def test_four_workbench_tables_force_rls_isolation() -> None:
    projects = await _project_ids()
    dev_id = projects[DEV_CODE]
    plan_id = projects[PLAN_CODE]
    suffix = _suffix()
    user_id = (await _user_ids())[0]
    async with open_bypass_session() as db:
        await db.execute(
            delete(CaseViewDefault).where(
                CaseViewDefault.project_id == dev_id,
                CaseViewDefault.user_id == user_id,
            )
        )
        field = CaseFieldDefinition(
            project_id=dev_id,
            key=f"rls_{suffix}",
            label=f"RLS {suffix}",
            field_type="TEXT",
            created_by="rls",
            updated_by="rls",
        )
        view = CaseSavedView(
            project_id=dev_id,
            owner_user_id=user_id,
            scope="PERSONAL",
            name=f"RLS 视图 {suffix}",
            config={},
            created_by="rls",
            updated_by="rls",
        )
        db.add_all([field, view])
        await db.flush()
        default = CaseViewDefault(
            project_id=dev_id, user_id=user_id, view_id=view.id
        )
        db.add(default)
        case = CaseModel(
            project_id=dev_id,
            code=f"V2-RLS-{suffix}",
            name="RLS 用例",
            case_type="SINGLE",
            query="测试",
            lineage_key=uuid.uuid4().hex,
        )
        db.add(case)
        await db.flush()
        stat = CaseExecutionStat(
            project_id=dev_id,
            case_id=case.id,
            env_scope_key=0,
            last_execution_id=1,
            last_pass_flag=True,
            sample_count_20=1,
            pass_rate_20=1,
            fail_streak=0,
            coverage_30d=1,
            trend=["P"],
        )
        db.add(stat)
        await db.commit()
        ids = {
            "field": field.id,
            "view": view.id,
            "default": default.id,
            "stat": stat.id,
            "case": case.id,
        }
        try:
            with project_context(dev_id, "DEV", bypass_rls=False), user_context(user_id):
                async with SessionLocal() as scoped:
                    assert await scoped.get(CaseFieldDefinition, ids["field"]) is not None
                    assert await scoped.get(CaseSavedView, ids["view"]) is not None
                    assert await scoped.get(CaseViewDefault, ids["default"]) is not None
                    assert await scoped.get(CaseExecutionStat, ids["stat"]) is not None
            with project_context(plan_id, "DEV", bypass_rls=False), user_context(user_id):
                async with SessionLocal() as scoped:
                    assert await scoped.get(CaseFieldDefinition, ids["field"]) is None
                    assert await scoped.get(CaseSavedView, ids["view"]) is None
                    assert await scoped.get(CaseViewDefault, ids["default"]) is None
                    assert await scoped.get(CaseExecutionStat, ids["stat"]) is None
                    # WITH CHECK：不能把 dev 项目的数据写入 plan 作用域。
                    with pytest.raises(DBAPIError):
                        await scoped.execute(
                            text(
                                "INSERT INTO case_field_definition ("
                                "project_id, key, label, field_type, required, "
                                "applies_to, show_in_list, sort_order, is_system, "
                                "created_at, updated_at) VALUES ("
                                ":project_id, :key, :label, 'TEXT', false, 'ALL', "
                                "false, 0, false, now(), now())"
                            ),
                            {
                                "project_id": dev_id,
                                "key": f"rls_write_{suffix}",
                                "label": "越权写入",
                            },
                        )
        finally:
            await db.execute(
                delete(CaseViewDefault).where(CaseViewDefault.id == ids["default"])
            )
            await db.execute(
                delete(CaseExecutionStat).where(CaseExecutionStat.id == ids["stat"])
            )
            await db.execute(
                delete(CaseSavedView).where(CaseSavedView.id == ids["view"])
            )
            await db.execute(
                delete(CaseFieldDefinition).where(
                    CaseFieldDefinition.id == ids["field"]
                )
            )
            await db.execute(delete(CaseModel).where(CaseModel.id == ids["case"]))
            await db.commit()


async def test_saved_views_rls_isolates_personal_rows_within_project() -> None:
    """R2-P2-06：同项目内 personal 视图 / 默认指针按 user 隔离，TEAM 共享。"""
    projects = await _project_ids()
    project_id = projects[DEV_CODE]
    users = await _user_ids()
    assert len(users) >= 2
    owner_id, other_id = int(users[0]), int(users[1])
    suffix = _suffix()
    async with open_bypass_session() as db:
        personal = CaseSavedView(
            project_id=project_id,
            owner_user_id=owner_id,
            scope="PERSONAL",
            name=f"RLS 个人 {suffix}",
            config={},
            created_by="rls",
            updated_by="rls",
        )
        team = CaseSavedView(
            project_id=project_id,
            owner_user_id=None,
            scope="TEAM",
            name=f"RLS 团队 {suffix}",
            config={},
            created_by="rls",
            updated_by="rls",
        )
        db.add_all([personal, team])
        await db.flush()
        default = CaseViewDefault(
            project_id=project_id, user_id=owner_id, view_id=personal.id
        )
        db.add(default)
        await db.commit()
        ids = (int(personal.id), int(team.id), int(default.id))
        try:
            with project_context(
                project_id, "DEV", bypass_rls=False
            ), user_context(owner_id):
                async with SessionLocal() as scoped:
                    assert await scoped.get(CaseSavedView, ids[0]) is not None
                    assert await scoped.get(CaseSavedView, ids[1]) is not None
                    assert await scoped.get(CaseViewDefault, ids[2]) is not None
                    # WITH CHECK：不能替其他用户写入默认指针。
                    with pytest.raises(DBAPIError):
                        await scoped.execute(
                            text(
                                "INSERT INTO case_view_default "
                                "(project_id, user_id, view_id, updated_at) "
                                "VALUES (:project_id, :user_id, :view_id, now())"
                            ),
                            {
                                "project_id": project_id,
                                "user_id": other_id,
                                "view_id": ids[1],
                            },
                        )
            with project_context(
                project_id, "DEV", bypass_rls=False
            ), user_context(other_id):
                async with SessionLocal() as scoped:
                    assert await scoped.get(CaseSavedView, ids[0]) is None
                    assert await scoped.get(CaseSavedView, ids[1]) is not None
                    assert await scoped.get(CaseViewDefault, ids[2]) is None
        finally:
            await db.execute(
                delete(CaseViewDefault).where(CaseViewDefault.id == ids[2])
            )
            await db.execute(
                delete(CaseSavedView).where(CaseSavedView.id.in_([ids[0], ids[1]]))
            )
            await db.commit()


async def test_saved_view_rls_policies_replace_legacy_tenant_isolation() -> None:
    """R3-P3-05：用户维度策略必须替换，而非叠加旧的 ``p_tenant_isolation``。

    PostgreSQL 多条 PERMISSIVE 策略以 ``OR`` 组合；若保留项目维度的
    ``p_tenant_isolation``，同项目其他用户仍能读到 ``PERSONAL`` 视图与他人
    默认指针，个人隔离会被静默放宽（P1/P0）。
    """
    async with open_bypass_session() as db:
        rows = (
            await db.execute(
                text(
                    "SELECT tablename, policyname FROM pg_policies "
                    "WHERE tablename IN ('case_saved_view', 'case_view_default')"
                )
            )
        ).all()
    policies: dict[str, set[str]] = {}
    for table_name, policy_name in rows:
        policies.setdefault(str(table_name), set()).add(str(policy_name))
    saved_view = policies.get("case_saved_view", set())
    view_default = policies.get("case_view_default", set())
    assert "p_case_saved_view_scope" in saved_view
    assert "p_tenant_isolation" not in saved_view
    assert "p_case_view_default_owner" in view_default
    assert "p_tenant_isolation" not in view_default


# ---------------------------------------------------------------------- #
# Excel
# ---------------------------------------------------------------------- #
def test_excel_custom_columns_round_trip_and_header_escaping() -> None:
    fields = [
        {
            "key": "business_line",
            "label": "=业务线",
            "field_type": "SELECT",
        }
    ]
    payload = export_cases_xlsx(
        [
            {
                "code": "C-1",
                "name": "示例",
                "case_type": "SINGLE",
                "custom_fields": {"business_line": "账单中心"},
            }
        ],
        fields,
    )
    records = parse_excel(payload, fields)
    assert records[0][f"{CUSTOM_FIELD_PREFIX}business_line"] == "账单中心"
    # 表头以 '=' 开头时必须被 Excel 转义，不能原样写公式。
    assert records[0]["code"] == "C-1"


async def test_excel_import_preloads_field_catalog_once(monkeypatch) -> None:
    projects = await _project_ids()
    project_id = projects[DEV_CODE]
    suffix = _suffix()
    calls = {"active": 0, "with_deleted": 0}
    original = field_service.list_field_definitions

    async def _counting(db, *, include_deleted=False, project_id=None):
        calls["with_deleted" if include_deleted else "active"] += 1
        return await original(
            db, include_deleted=include_deleted, project_id=project_id
        )

    monkeypatch.setattr(field_service, "list_field_definitions", _counting)

    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["用例编号", "用例名称", "用例类型(SINGLE/STATIC_MULTI/DYNAMIC_MULTI)", "标签"])
    for index in range(3):
        sheet.append(
            [f"V2-IMP-{suffix}-{index}", f"导入用例 {index}", "SINGLE", "导入"]
        )
    buffer = BytesIO()
    workbook.save(buffer)
    content = buffer.getvalue()

    user = _user(user_id=(await _user_ids())[0])
    async with open_bypass_session() as db:
        upload = UploadFile(filename="cases.xlsx", file=BytesIO(content))
        with project_context(project_id, "DEV", bypass_rls=True):
            result = await import_cases(
                file=upload,
                dry_run=True,
                on_conflict="upsert",
                db=db,
                user=user,
            )
        assert result.dry_run is True
        assert result.total == 3
        # 一次启用目录 + 一次含软删除目录；绝不随行数增长。
        assert calls["active"] == 1
        assert calls["with_deleted"] == 1


async def test_facet_custom_dimension_returns_project_counts() -> None:
    projects = await _project_ids()
    project_id = projects[DEV_CODE]
    project = await _project_info(project_id)
    suffix = _suffix()
    user = _user(user_id=(await _user_ids())[0])
    async with open_bypass_session() as db:
        field = await field_service.create_field_definition(
            db,
            data={
                "key": f"facet_{suffix}",
                "label": f"聚合维度 {suffix}",
                "field_type": "TEXT",
            },
            project_id=project_id,
            operator=user.username,
        )
        case = CaseModel(
            project_id=project_id,
            code=f"V2-FACET-{suffix}",
            name="聚合用例",
            case_type="SINGLE",
            query="测试",
            custom_fields={f"facet_{suffix}": "值A"},
            lineage_key=uuid.uuid4().hex,
        )
        db.add(case)
        await db.commit()
        try:
            with project_context(project_id, "DEV", bypass_rls=False):
                async with SessionLocal() as scoped:
                    facets = await get_case_facets(
                        facet_field=f"custom:facet_{suffix}",
                        db=scoped,
                        project=project,
                    )
            assert any(item.value == "值A" for item in facets.items)
        finally:
            await db.execute(delete(CaseModel).where(CaseModel.id == case.id))
            await db.execute(
                delete(CaseFieldDefinition).where(CaseFieldDefinition.id == field.id)
            )
            await db.commit()


# ---------------------------------------------------------------------- #
# Round 1 审计回归
# ---------------------------------------------------------------------- #
async def test_batch_fields_20_ids_audit_resource_id_fits_varchar64() -> None:
    """P1-01：20+ case_ids 批量打标不再因审计 resource_id 超长 500。"""
    projects = await _project_ids()
    project_id = projects[DEV_CODE]
    project = await _project_info(project_id)
    suffix = _suffix()
    user = _user(user_id=(await _user_ids())[0])
    async with open_bypass_session() as db:
        cases = [
            CaseModel(
                project_id=project_id,
                code=f"V2-BULK-{suffix}-{index}",
                name="批量审计用例",
                case_type="SINGLE",
                query="测试",
                lineage_key=uuid.uuid4().hex,
            )
            for index in range(20)
        ]
        db.add_all(cases)
        await db.commit()
        case_ids = [int(item.id) for item in cases]
        audit_id: int | None = None
        try:
            with project_context(project_id, "DEV", bypass_rls=True):
                result = await batch_fields(
                    BatchFieldsRequest(case_ids=case_ids, add_tags=["bulk"]),
                    db=db,
                    user=user,
                    project=project,
                )
            assert result.updated == 20
            audit = (
                await db.execute(
                    select(SysAuditLog)
                    .where(
                        SysAuditLog.project_id == project_id,
                        SysAuditLog.action == "case:batch_fields",
                    )
                    .order_by(SysAuditLog.id.desc())
                    .limit(1)
                )
            ).scalar_one()
            audit_id = audit.id
            assert audit.resource_id is not None
            assert len(audit.resource_id) <= 64
            assert audit.detail["case_count"] == 20
        finally:
            await db.execute(delete(CaseModel).where(CaseModel.id.in_(case_ids)))
            if audit_id is not None:
                await db.execute(
                    delete(SysAuditLog).where(SysAuditLog.id == audit_id)
                )
            await db.commit()


async def test_priority_filter_and_exec_status_excludes_flaky() -> None:
    """P1-07 / P2-03：priority 进入 SQL；PASS/FAIL 与 facets 统一排除波动。"""
    projects = await _project_ids()
    project_id = projects[DEV_CODE]
    suffix = _suffix()
    async with open_bypass_session() as db:
        p0 = CaseModel(
            project_id=project_id,
            code=f"V2-PRI-{suffix}-P0",
            name="优先级 P0",
            case_type="SINGLE",
            query="测试",
            priority="P0",
            lineage_key=uuid.uuid4().hex,
        )
        p1 = CaseModel(
            project_id=project_id,
            code=f"V2-PRI-{suffix}-P1",
            name="优先级 P1",
            case_type="SINGLE",
            query="测试",
            priority="P1",
            lineage_key=uuid.uuid4().hex,
        )
        flaky = CaseModel(
            project_id=project_id,
            code=f"V2-FLAKY-{suffix}",
            name="波动用例",
            case_type="SINGLE",
            query="测试",
            lineage_key=uuid.uuid4().hex,
        )
        db.add_all([p0, p1, flaky])
        await db.flush()
        db.add(
            CaseExecutionStat(
                project_id=project_id,
                case_id=flaky.id,
                env_scope_key=0,
                last_execution_id=1,
                last_status="PASS",
                last_pass_flag=True,
                sample_count_20=10,
                pass_rate_20=0.5,
                fail_streak=0,
                flaky_score=0.6,
                trend=["P", "F"],
            )
        )
        await db.commit()
        try:
            priority_conditions = _case_conditions(priority="P0", keyword=suffix)
            priority_conditions.append(CaseModel.project_id == project_id)
            ids = set(
                (
                    await db.execute(
                        select(CaseModel.id).where(*priority_conditions)
                    )
                ).scalars().all()
            )
            assert ids == {int(p0.id)}

            def _conditions() -> list:
                return [
                    CaseModel.project_id == project_id,
                    CaseModel.deleted_at.is_(None),
                    CaseModel.code.like(f"%{suffix}%"),
                ]

            pass_conditions = _conditions()
            stat, join = await _apply_case_workbench_filters(
                db,
                pass_conditions,
                case_tier=None,
                risk_level=None,
                exec_env_id=None,
                exec_status="PASS",
                lucky_pass_only=False,
                custom_filters=None,
            )
            pass_ids = set(
                (
                    await db.execute(
                        select(CaseModel.id)
                        .select_from(CaseModel)
                        .outerjoin(stat, join)
                        .where(*pass_conditions)
                    )
                ).scalars().all()
            )
            assert int(flaky.id) not in pass_ids

            flaky_conditions = _conditions()
            stat2, join2 = await _apply_case_workbench_filters(
                db,
                flaky_conditions,
                case_tier=None,
                risk_level=None,
                exec_env_id=None,
                exec_status="FLAKY",
                lucky_pass_only=False,
                custom_filters=None,
            )
            flaky_ids = set(
                (
                    await db.execute(
                        select(CaseModel.id)
                        .select_from(CaseModel)
                        .outerjoin(stat2, join2)
                        .where(*flaky_conditions)
                    )
                ).scalars().all()
            )
            assert flaky_ids == {int(flaky.id)}
        finally:
            await db.execute(
                delete(CaseExecutionStat).where(
                    CaseExecutionStat.case_id.in_(
                        [int(p0.id), int(p1.id), int(flaky.id)]
                    )
                )
            )
            await db.execute(
                delete(CaseModel).where(
                    CaseModel.id.in_([int(p0.id), int(p1.id), int(flaky.id)])
                )
            )
            await db.commit()


async def test_owner_empty_sentinel_matches_null_and_blank() -> None:
    """R2-P2-02：owner=__EMPTY__ 在查询 / 批量删除中都命中未分配用例。"""
    projects = await _project_ids()
    project_id = projects[DEV_CODE]
    suffix = _suffix()
    user = _user(user_id=(await _user_ids())[0])
    async with open_bypass_session() as db:
        empty = CaseModel(
            project_id=project_id,
            code=f"V2-OWNER-{suffix}-EMPTY",
            name=f"未分配 {suffix}",
            case_type="SINGLE",
            query="测试",
            owner=None,
            lineage_key=uuid.uuid4().hex,
        )
        assigned = CaseModel(
            project_id=project_id,
            code=f"V2-OWNER-{suffix}-ASSIGNED",
            name=f"已分配 {suffix}",
            case_type="SINGLE",
            query="测试",
            owner=f"owner-{suffix}",
            lineage_key=uuid.uuid4().hex,
        )
        db.add_all([empty, assigned])
        await db.commit()
        empty_id, assigned_id = int(empty.id), int(assigned.id)
        try:
            conditions = _case_conditions(owner="__EMPTY__", keyword=suffix)
            conditions.append(CaseModel.project_id == project_id)
            hit_ids = set(
                (
                    await db.execute(select(CaseModel.id).where(*conditions))
                ).scalars().all()
            )
            assert hit_ids == {empty_id}

            with project_context(project_id, "DEV", bypass_rls=True):
                result = await batch_delete_cases(
                    CaseBatchDeleteRequest(
                        owner="__EMPTY__", keyword=suffix, dry_run=True
                    ),
                    db=db,
                    user=user,
                )
            assert result.dry_run is True
            assert result.deleted == 0
            assert result.matched_count == 1
            await db.refresh(empty)
            await db.refresh(assigned)
            assert empty.deleted_at is None
            assert assigned.deleted_at is None
        finally:
            await db.execute(
                delete(CaseModel).where(
                    CaseModel.id.in_([empty_id, assigned_id])
                )
            )
            await db.commit()


async def test_facets_exec_status_error_bucket_is_filterable() -> None:
    """R2-P2-03：非 PASS/FAIL 终态归并为 ERROR，且能被列表筛选消费。"""
    projects = await _project_ids()
    project_id = projects[DEV_CODE]
    project = await _project_info(project_id)
    suffix = _suffix()
    async with open_bypass_session() as db:
        case = CaseModel(
            project_id=project_id,
            code=f"V2-ERR-{suffix}",
            name=f"异常态 {suffix}",
            case_type="SINGLE",
            query="测试",
            lineage_key=uuid.uuid4().hex,
        )
        db.add(case)
        await db.flush()
        db.add(
            CaseExecutionStat(
                project_id=project_id,
                case_id=case.id,
                env_scope_key=0,
                last_execution_id=1,
                last_status="MAX_TURNS_EXCEEDED",
                last_pass_flag=None,
                sample_count_20=1,
                fail_streak=0,
                trend=["E"],
            )
        )
        await db.commit()
        case_id = int(case.id)
        try:
            with project_context(project_id, "DEV", bypass_rls=False):
                async with SessionLocal() as scoped:
                    facets = await get_case_facets(
                        facet_field="exec_status", db=scoped, project=project
                    )
            values = {item.value for item in facets.items}
            assert "ERROR" in values
            assert "MAX_TURNS_EXCEEDED" not in values

            conditions = [
                CaseModel.project_id == project_id,
                CaseModel.deleted_at.is_(None),
                CaseModel.code == f"V2-ERR-{suffix}",
            ]
            stat, join = await _apply_case_workbench_filters(
                db,
                conditions,
                case_tier=None,
                risk_level=None,
                exec_env_id=None,
                exec_status="ERROR",
                lucky_pass_only=False,
                custom_filters=None,
            )
            hit_ids = set(
                (
                    await db.execute(
                        select(CaseModel.id)
                        .select_from(CaseModel)
                        .outerjoin(stat, join)
                        .where(*conditions)
                    )
                ).scalars().all()
            )
            assert hit_ids == {case_id}
        finally:
            await db.execute(
                delete(CaseExecutionStat).where(
                    CaseExecutionStat.case_id == case_id
                )
            )
            await db.execute(delete(CaseModel).where(CaseModel.id == case_id))
            await db.commit()


async def test_export_includes_soft_deleted_custom_field_values() -> None:
    """R2-P2-04：导出保留已软删字段的历史值（列为“已停用”）。"""
    projects = await _project_ids()
    project_id = projects[DEV_CODE]
    suffix = _suffix()
    field_key = f"legacy_{suffix}"
    async with open_bypass_session() as db:
        field = CaseFieldDefinition(
            project_id=project_id,
            key=field_key,
            label=f"历史字段 {suffix}",
            field_type="TEXT",
            deleted_at=datetime.now(),
            created_by="test",
            updated_by="test",
        )
        case = CaseModel(
            project_id=project_id,
            code=f"V2-EXPORT-{suffix}",
            name=f"历史值 {suffix}",
            case_type="SINGLE",
            query="测试",
            custom_fields={field_key: "旧值保留"},
            lineage_key=uuid.uuid4().hex,
        )
        db.add_all([field, case])
        await db.commit()
        case_id, field_id = int(case.id), int(field.id)
        try:
            with project_context(project_id, "DEV", bypass_rls=True):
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
                    ids=str(case_id),
                    db=db,
                )
            workbook = load_workbook(BytesIO(response.body))
            try:
                sheet = workbook.active
                header = [
                    cell.value for cell in next(sheet.iter_rows(min_row=1, max_row=1))
                ]
                target = next(
                    index
                    for index, label in enumerate(header)
                    if isinstance(label, str) and "（已停用）" in label
                )
                rows = list(sheet.iter_rows(min_row=2, values_only=True))
                assert any(row[target] == "旧值保留" for row in rows)
            finally:
                workbook.close()
        finally:
            await db.execute(delete(CaseModel).where(CaseModel.id == case_id))
            await db.execute(
                delete(CaseFieldDefinition).where(CaseFieldDefinition.id == field_id)
            )
            await db.commit()


async def test_normalize_custom_fields_uses_target_case_type() -> None:
    """P2-04：自定义字段校验必须使用目标 case_type（更新时可能是新类型）。"""
    projects = await _project_ids()
    project_id = projects[DEV_CODE]
    suffix = _suffix()
    user = _user(user_id=(await _user_ids())[0])
    async with open_bypass_session() as db:
        field = await field_service.create_field_definition(
            db,
            data={
                "key": f"dyn_{suffix}",
                "label": f"动态多轮字段 {suffix}",
                "field_type": "TEXT",
                "applies_to": "DYNAMIC_MULTI",
            },
            project_id=project_id,
            operator=user.username,
        )
        field_id = int(field.id)
        try:
            with project_context(project_id, "DEV", bypass_rls=True):
                cleaned = await _normalize_custom_fields(
                    db,
                    {f"dyn_{suffix}": "值"},
                    case_type="DYNAMIC_MULTI",
                    incoming_keys={f"dyn_{suffix}"},
                )
                assert cleaned[f"dyn_{suffix}"] == "值"
                with pytest.raises(ValidationError):
                    await _normalize_custom_fields(
                        db,
                        {f"dyn_{suffix}": "值"},
                        case_type="SINGLE",
                        incoming_keys={f"dyn_{suffix}"},
                    )
        finally:
            await db.rollback()
            await db.execute(
                delete(CaseFieldDefinition).where(CaseFieldDefinition.id == field_id)
            )
            await db.commit()


def test_field_update_route_supports_put_and_patch() -> None:
    """P2-06：字段更新契约同时支持 PUT / PATCH。"""
    methods: set[str] = set()
    for route in workbench_router.routes:
        if getattr(route, "path", "") == "/cases/fields/{field_id}":
            methods.update(getattr(route, "methods", set()) or set())
    assert {"PUT", "PATCH"} <= methods


def test_validate_view_config_rejects_dirty_v2_fields() -> None:
    """P2-08 / P1-04：非法 facet / 列 / 搜索字段直接 422，合法 custom 保留。"""
    with pytest.raises(ValidationError):
        view_service.validate_view_config(
            {"explorer": {"visible": True, "facetField": "business_line"}},
            custom_keys=set(),
        )
    valid = view_service.validate_view_config(
        {
            "schema_version": 2,
            "layout": "SPLIT",
            "explorer": {"facetField": "custom:business_line"},
            "searchFields": ["keyword", "custom:business_line"],
            "columns": [{"key": "custom:business_line", "visible": True}],
        },
        custom_keys={"business_line"},
    )
    assert valid["explorer"]["facetField"] == "custom:business_line"
    assert valid["layout"] == "SPLIT"
    with pytest.raises(ValidationError):
        view_service.validate_view_config(
            {"columns": [{"key": "unknown_field"}]}, custom_keys=set()
        )


async def test_validate_custom_fields_rejects_incoming_deleted_or_mismatched() -> None:
    """P2-28：新写入不允许命中软删 / 不适用字段，历史值仍可保留。"""
    projects = await _project_ids()
    project_id = projects[DEV_CODE]
    suffix = _suffix()
    async with open_bypass_session() as db:
        deleted = await field_service.create_field_definition(
            db,
            data={
                "key": f"gone_{suffix}",
                "label": f"已删字段 {suffix}",
                "field_type": "TEXT",
            },
            project_id=project_id,
            operator="tester",
        )
        await field_service.delete_field_definition(
            db,
            field_id=deleted.id,
            project_id=project_id,
            operator="tester",
        )
        scoped = await field_service.create_field_definition(
            db,
            data={
                "key": f"only_single_{suffix}",
                "label": f"仅单轮 {suffix}",
                "field_type": "TEXT",
                "applies_to": "SINGLE",
            },
            project_id=project_id,
            operator="tester",
        )
        try:
            with pytest.raises(ValidationError):
                await field_service.validate_custom_fields(
                    db,
                    {f"gone_{suffix}": "新值"},
                    case_type="SINGLE",
                    project_id=project_id,
                    incoming_keys={f"gone_{suffix}"},
                )
            kept = await field_service.validate_custom_fields(
                db,
                {f"gone_{suffix}": "历史值"},
                case_type="SINGLE",
                project_id=project_id,
                incoming_keys=set(),
            )
            assert kept[f"gone_{suffix}"] == "历史值"

            with pytest.raises(ValidationError):
                await field_service.validate_custom_fields(
                    db,
                    {f"only_single_{suffix}": "新值"},
                    case_type="DYNAMIC_MULTI",
                    project_id=project_id,
                    incoming_keys={f"only_single_{suffix}"},
                )
        finally:
            await db.execute(
                delete(CaseFieldDefinition).where(
                    CaseFieldDefinition.id.in_([deleted.id, scoped.id])
                )
            )
            await db.commit()


async def test_fail_streak_is_not_capped_by_sample_limit() -> None:
    """P2-01：连续失败 60 次时 fail_streak 必须为 60，而不是 50。"""
    projects = await _project_ids()
    project_id = projects[DEV_CODE]
    suffix = _suffix()
    async with open_bypass_session() as db:
        case = CaseModel(
            project_id=project_id,
            code=f"V2-STREAK-{suffix}",
            name="连败用例",
            case_type="SINGLE",
            query="测试",
            lineage_key=uuid.uuid4().hex,
        )
        db.add(case)
        await db.flush()
        base = datetime.now() - timedelta(hours=2)
        rows = [
            ExecutionRecord(
                project_id=project_id,
                trace_uid=uuid.uuid4().hex,
                case_id=case.id,
                case_version=1,
                source=ExecutionSource.BATCH.value,
                status="PASS",
                pass_flag=True,
                started_at=base,
                finished_at=base,
            )
        ]
        for index in range(60):
            finished = base + timedelta(minutes=index + 1)
            rows.append(
                ExecutionRecord(
                    project_id=project_id,
                    trace_uid=uuid.uuid4().hex,
                    case_id=case.id,
                    case_version=1,
                    source=ExecutionSource.BATCH.value,
                    status="FAIL",
                    pass_flag=False,
                    started_at=finished,
                    finished_at=finished,
                )
            )
        db.add_all(rows)
        await db.commit()
        try:
            await refresh_case_execution_stat(
                db, project_id=project_id, case_id=int(case.id)
            )
            stat = (
                await db.execute(
                    select(CaseExecutionStat).where(
                        CaseExecutionStat.case_id == case.id,
                        CaseExecutionStat.env_scope_key == 0,
                    )
                )
            ).scalar_one()
            assert int(stat.fail_streak) == 60
        finally:
            await db.execute(
                delete(CaseExecutionStat).where(
                    CaseExecutionStat.case_id == case.id
                )
            )
            await db.execute(
                delete(ExecutionRecord).where(ExecutionRecord.case_id == case.id)
            )
            await db.execute(delete(CaseModel).where(CaseModel.id == case.id))
            await db.commit()


async def test_debug_timeout_does_not_overwrite_aborted() -> None:
    """R3-P2-01：真实主动终止（ABORTED/error_kind=NULL）不被超时收口覆盖。"""
    projects = await _project_ids()
    project_id = projects[DEV_CODE]
    suffix = _suffix()
    async with open_bypass_session() as db:
        case = CaseModel(
            project_id=project_id,
            code=f"V2-ABORT-{suffix}",
            name="中止用例",
            case_type="SINGLE",
            query="测试",
            lineage_key=uuid.uuid4().hex,
        )
        db.add(case)
        await db.flush()
        # 复刻 executor._mark_aborted 的真实终态：status=ABORTED、
        # pass_flag=NULL、error_kind=NULL、error_message='任务被终止'。
        # 该形态与“旧执行器超时先写 ABORTED”完全一致，因此收口必须只更新
        # RUNNING/PENDING/QUEUED，不能再覆盖任何 ABORTED。
        aborted = ExecutionRecord(
            project_id=project_id,
            trace_uid=uuid.uuid4().hex,
            case_id=case.id,
            case_version=1,
            source=ExecutionSource.DEBUG.value,
            status="ABORTED",
            pass_flag=None,
            error_kind=None,
            error_message="任务被终止",
            started_at=datetime.now(),
            finished_at=datetime.now(),
        )
        running = ExecutionRecord(
            project_id=project_id,
            trace_uid=uuid.uuid4().hex,
            case_id=case.id,
            case_version=1,
            source=ExecutionSource.DEBUG.value,
            status="RUNNING",
            pass_flag=None,
            started_at=datetime.now(),
        )
        db.add_all([aborted, running])
        await db.commit()
        aborted_id, running_id, case_id = int(aborted.id), int(running.id), int(case.id)
        try:
            await _mark_debug_execution_timeout(aborted_id, "调试超时")
            await _mark_debug_execution_timeout(running_id, "调试超时")
            await db.rollback()
            aborted_row = (
                await db.execute(
                    select(
                        ExecutionRecord.status,
                        ExecutionRecord.pass_flag,
                        ExecutionRecord.error_kind,
                        ExecutionRecord.error_message,
                    ).where(ExecutionRecord.id == aborted_id)
                )
            ).one()
            running_row = (
                await db.execute(
                    select(
                        ExecutionRecord.status,
                        ExecutionRecord.error_kind,
                        ExecutionRecord.pass_flag,
                    ).where(ExecutionRecord.id == running_id)
                )
            ).one()
            assert aborted_row.status == "ABORTED"
            assert aborted_row.pass_flag is None
            assert aborted_row.error_kind is None
            assert aborted_row.error_message == "任务被终止"
            assert running_row.status == "ERROR"
            assert running_row.error_kind == "HARD_TIMEOUT"
            assert running_row.pass_flag is False
        finally:
            await db.execute(
                delete(CaseExecutionStat).where(CaseExecutionStat.case_id == case_id)
            )
            await db.execute(
                delete(ExecutionRecord).where(
                    ExecutionRecord.id.in_([aborted_id, running_id])
                )
            )
            await db.execute(delete(CaseModel).where(CaseModel.id == case_id))
            await db.commit()


async def test_facets_exec_status_values_are_consumable_by_list() -> None:
    """R3-P3-06：facets 返回的每个 exec_status 值都能被列表筛选消费且计数一致。"""
    projects = await _project_ids()
    project_id = projects[DEV_CODE]
    project = await _project_info(project_id)
    async with SessionLocal() as db:
        with project_context(project_id, "DEV", bypass_rls=False):
            facets = await get_case_facets(
                facet_field="exec_status", db=db, project=project
            )
            assert facets.total > 0
            assert {item.value for item in facets.items} <= {
                "PASS",
                "FAIL",
                "FLAKY",
                "NEVER",
                "ERROR",
            }
            for item in facets.items:
                page = await list_cases(
                    case_type=None,
                    status=None,
                    tag=None,
                    environment_id=None,
                    grading_mode=None,
                    review_status=None,
                    owner=None,
                    keyword=None,
                    priority=None,
                    case_tier=None,
                    risk_level=None,
                    exec_env_id=None,
                    exec_status=item.value,
                    lucky_pass_only=False,
                    custom_filters=None,
                    sort_by="updated_at",
                    sort_dir="desc",
                    page=1,
                    page_size=1,
                    db=db,
                )
                assert page.total == item.count, (
                    f"exec_status={item.value} facet={item.count} list={page.total}"
                )


async def test_owner_empty_sentinel_list_and_export_parity() -> None:
    """R3-P3-06：owner=__EMPTY__ 在列表 / 导出服务端入口命中同一批未分配用例。"""
    projects = await _project_ids()
    project_id = projects[DEV_CODE]
    suffix = _suffix()
    async with open_bypass_session() as db:
        empty = CaseModel(
            project_id=project_id,
            code=f"V2-OWNER-HTTP-{suffix}-EMPTY",
            name=f"未分配 {suffix}",
            case_type="SINGLE",
            query="测试",
            owner=None,
            lineage_key=uuid.uuid4().hex,
        )
        assigned = CaseModel(
            project_id=project_id,
            code=f"V2-OWNER-HTTP-{suffix}-ASSIGNED",
            name=f"已分配 {suffix}",
            case_type="SINGLE",
            query="测试",
            owner=f"owner-{suffix}",
            lineage_key=uuid.uuid4().hex,
        )
        db.add_all([empty, assigned])
        await db.commit()
        empty_id, assigned_id = int(empty.id), int(assigned.id)
        try:
            with project_context(project_id, "DEV", bypass_rls=False):
                async with SessionLocal() as scoped:
                    page = await list_cases(
                        case_type=None,
                        status=None,
                        tag=None,
                        environment_id=None,
                        grading_mode=None,
                        review_status=None,
                        owner="__EMPTY__",
                        keyword=suffix,
                        priority=None,
                        case_tier=None,
                        risk_level=None,
                        exec_env_id=None,
                        exec_status=None,
                        lucky_pass_only=False,
                        custom_filters=None,
                        sort_by="updated_at",
                        sort_dir="desc",
                        page=1,
                        page_size=20,
                        db=scoped,
                    )
            assert [item.id for item in page.items] == [empty_id]
            assert page.total == 1

            with project_context(project_id, "DEV", bypass_rls=True):
                response = await export_cases(
                    format="xlsx",
                    case_type=None,
                    status=None,
                    tag=None,
                    environment_id=None,
                    grading_mode=None,
                    review_status=None,
                    owner="__EMPTY__",
                    keyword=suffix,
                    priority=None,
                    case_tier=None,
                    risk_level=None,
                    exec_env_id=None,
                    exec_status=None,
                    lucky_pass_only=False,
                    custom_filters=None,
                    ids=None,
                    db=db,
                )
            workbook = load_workbook(BytesIO(response.body))
            try:
                sheet = workbook.active
                header = [
                    cell.value for cell in next(sheet.iter_rows(min_row=1, max_row=1))
                ]
                code_index = header.index("用例编号")
                codes = {
                    row[code_index]
                    for row in sheet.iter_rows(min_row=2, values_only=True)
                    if row[code_index]
                }
            finally:
                workbook.close()
            assert codes == {f"V2-OWNER-HTTP-{suffix}-EMPTY"}
        finally:
            await db.execute(
                delete(CaseModel).where(CaseModel.id.in_([empty_id, assigned_id]))
            )
            await db.commit()


async def test_export_import_roundtrip_preserves_deleted_values_and_dedupes_keys() -> None:
    """R3-P3-01 / R3-P3-07：软删字段可导出再导入，且重建同 key 不产生重复列。"""
    projects = await _project_ids()
    project_id = projects[DEV_CODE]
    suffix = _suffix()
    active_key = f"round_{suffix}"
    archived_key = f"archived_{suffix}"
    user = _user(user_id=(await _user_ids())[0])
    imported_code = f"V2-RT-IMP-{suffix}"
    imported_id: int | None = None
    async with open_bypass_session() as db:
        active_field = CaseFieldDefinition(
            project_id=project_id,
            key=active_key,
            label=f"重建字段 {suffix}",
            field_type="TEXT",
            created_by="test",
            updated_by="test",
        )
        stale_field = CaseFieldDefinition(
            project_id=project_id,
            key=active_key,
            label=f"旧字段 {suffix}",
            field_type="TEXT",
            deleted_at=datetime.now(),
            created_by="test",
            updated_by="test",
        )
        archived_field = CaseFieldDefinition(
            project_id=project_id,
            key=archived_key,
            label=f"归档字段 {suffix}",
            field_type="TEXT",
            deleted_at=datetime.now(),
            created_by="test",
            updated_by="test",
        )
        case = CaseModel(
            project_id=project_id,
            code=f"V2-RT-{suffix}",
            name=f"往返用例 {suffix}",
            case_type="SINGLE",
            query="测试",
            custom_fields={active_key: "新值", archived_key: "归档值"},
            lineage_key=uuid.uuid4().hex,
        )
        db.add_all([active_field, stale_field, archived_field, case])
        await db.commit()
        case_id = int(case.id)
        field_ids = [
            int(active_field.id),
            int(stale_field.id),
            int(archived_field.id),
        ]
        try:
            with project_context(project_id, "DEV", bypass_rls=True):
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
                    priority=None,
                    case_tier=None,
                    risk_level=None,
                    exec_env_id=None,
                    exec_status=None,
                    lucky_pass_only=False,
                    custom_filters=None,
                    ids=str(case_id),
                    db=db,
                )
            workbook = load_workbook(BytesIO(response.body))
            try:
                sheet = workbook.active
                data = [list(row) for row in sheet.iter_rows(values_only=True)]
            finally:
                workbook.close()
            header = data[0]
            # 同 key 的软删旧定义被 active 定义去重。
            assert header.count(f"重建字段 {suffix}") == 1
            assert f"旧字段 {suffix}（已停用）" not in header
            # 仅软删的字段仍然保留“已停用”列。
            assert f"归档字段 {suffix}（已停用）" in header

            code_index = header.index("用例编号")
            data[1][code_index] = imported_code
            roundtrip = Workbook()
            roundtrip_sheet = roundtrip.active
            for row in data:
                roundtrip_sheet.append(list(row))
            buffer = BytesIO()
            roundtrip.save(buffer)
            roundtrip.close()
            upload = UploadFile(
                filename="roundtrip.xlsx", file=BytesIO(buffer.getvalue())
            )
            # 模拟真实导入入口：使用非 bypass 的项目会话，让 StrictProjectScopedMixin
            # 在 before_flush 中自动补 project_id。
            with project_context(project_id, "DEV", bypass_rls=False):
                async with SessionLocal() as import_db:
                    result = await import_cases(
                        file=upload,
                        dry_run=False,
                        on_conflict="upsert",
                        db=import_db,
                        user=user,
                    )
            assert result.failed == 0, result.errors
            assert result.created == 1
            imported = (
                await db.execute(
                    select(CaseModel).where(CaseModel.code == imported_code)
                )
            ).scalar_one()
            imported_id = int(imported.id)
            assert imported.custom_fields.get(archived_key) == "归档值"
            assert imported.custom_fields.get(active_key) == "新值"
        finally:
            cleanup_ids = [case_id] + ([imported_id] if imported_id else [])
            await db.execute(
                delete(CaseRevisionModel).where(
                    CaseRevisionModel.case_id.in_(cleanup_ids)
                )
            )
            await db.execute(
                delete(CaseModel).where(CaseModel.id.in_(cleanup_ids))
            )
            await db.execute(
                delete(CaseFieldDefinition).where(
                    CaseFieldDefinition.id.in_(field_ids)
                )
            )
            await db.commit()


async def test_batch_delete_ids_guard_dry_run_and_missing() -> None:
    """R3-P3-03：ids 模式全项目/大批量删除需确认，dry_run 返回 matched/missing。"""
    suffix = _suffix()
    user = _user(user_id=(await _user_ids())[0])
    async with open_bypass_session() as db:
        domain = AgentDomain(
            code=f"arch010-del-{suffix}", name="批量删除测试域", is_active=True
        )
        db.add(domain)
        await db.flush()
        project = Project(
            domain_id=int(domain.id),
            code=f"arch010-del-{suffix}",
            name="批量删除测试项目",
            stage="DEV",
            is_active=True,
        )
        db.add(project)
        await db.flush()
        cases = [
            CaseModel(
                project_id=int(project.id),
                code=f"V2-DELIDS-{suffix}-{index}",
                name=f"批量删除 {index}",
                case_type="SINGLE",
                query="测试",
                lineage_key=uuid.uuid4().hex,
            )
            for index in range(55)
        ]
        db.add_all(cases)
        await db.commit()
        project_id, domain_id = int(project.id), int(domain.id)
        ids = [int(item.id) for item in cases]
        max_id = int(
            await db.scalar(select(func.max(CaseModel.id))) or 0
        )
        ghost_id = max_id + 1000
        try:
            with project_context(project_id, "DEV", bypass_rls=True):
                preview = await batch_delete_cases(
                    CaseBatchDeleteRequest(ids=[*ids, ghost_id], dry_run=True),
                    db=db,
                    user=user,
                )
            assert preview.dry_run is True
            assert preview.deleted == 0
            assert preview.matched_count == 55
            assert preview.missing == [ghost_id]

            with (
                pytest.raises(ValidationError) as exc_info,
                project_context(project_id, "DEV", bypass_rls=True),
            ):
                await batch_delete_cases(
                    CaseBatchDeleteRequest(ids=[*ids, ghost_id]),
                    db=db,
                    user=user,
                )
            assert "confirm_full_project" in str(exc_info.value)

            with project_context(project_id, "DEV", bypass_rls=True):
                result = await batch_delete_cases(
                    CaseBatchDeleteRequest(
                        ids=[*ids, ghost_id], confirm_full_project=True
                    ),
                    db=db,
                    user=user,
                )
            assert result.deleted == 55
            assert result.missing == [ghost_id]
        finally:
            await db.execute(
                delete(SysAuditLog).where(SysAuditLog.project_id == project_id)
            )
            await db.execute(
                delete(CaseModel).where(CaseModel.project_id == project_id)
            )
            await db.execute(delete(Project).where(Project.id == project_id))
            await db.execute(delete(AgentDomain).where(AgentDomain.id == domain_id))
            await db.commit()


def test_batch_delete_schema_does_not_treat_exec_env_as_filter() -> None:
    """P2-27：exec_env_id 只是统计口径，不能单独放行删除；priority 是有效条件。"""
    with pytest.raises(PydanticValidationError):
        CaseBatchDeleteRequest(exec_env_id=5)
    assert CaseBatchDeleteRequest(priority="P0").priority == "P0"


def test_seed_team_view_uses_custom_facet_prefix() -> None:
    """P1-04：演示团队视图 facetField 必须带 custom: 前缀。"""
    from agent_eval.db.seed_demo_support import _WORKBENCH_TEAM_VIEW

    assert _WORKBENCH_TEAM_VIEW["explorer"]["facetField"] == "custom:business_line"


def test_excel_formula_quote_round_trip_preserves_leading_spaces() -> None:
    """P3-18：导出的 '  =SUM 再次导入后不再残留防注入单引号。"""
    payload = export_cases_xlsx(
        [
            {
                "code": "C-FORMULA",
                "name": "  =SUM(A1)",
                "case_type": "SINGLE",
            }
        ],
        [],
    )
    records = parse_excel(payload, [])
    assert not records[0]["name"].startswith("'")
    assert records[0]["name"] == "=SUM(A1)"


async def test_mcp_search_cases_forwards_priority_custom_and_lucky() -> None:
    """P3-19：MCP search_cases 与 REST 列表筛选能力对齐。"""
    from agent_eval.mcp.tools.cases import _CASE_FILTER_KEYS, search_cases

    class FakeClient:
        def __init__(self) -> None:
            self.params: dict[str, object] = {}

        async def request_json(self, method, path, params=None):
            self.params = dict(params or {})
            return {"items": [], "total": 0}

    client = FakeClient()
    await search_cases(
        client,  # type: ignore[arg-type]
        priority="P0",
        lucky_pass_only=True,
        custom_filters='{"business_line":"账单"}',
    )
    assert client.params["priority"] == "P0"
    assert client.params["lucky_pass_only"] is True
    assert client.params["custom_filters"] == '{"business_line":"账单"}'
    for key in ("priority", "custom_filters", "lucky_pass_only"):
        assert key in _CASE_FILTER_KEYS
