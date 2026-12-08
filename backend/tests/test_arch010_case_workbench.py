"""ARCH-010 用例资产工作台：执行态聚合、分类树、自定义字段与 RLS 验收。"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, select

from agent_eval.core.context import project_context
from agent_eval.core.exceptions import ValidationError
from agent_eval.db.session import SessionLocal, open_bypass_session
from agent_eval.mcp.tools.cases import summarize_case
from agent_eval.models.case_workbench import (
    CaseCategory,
    CaseExecutionStat,
    CaseFieldDefinition,
)
from agent_eval.models.environment import Environment
from agent_eval.models.execution import ExecutionRecord
from agent_eval.models.test_case import TestCase
from agent_eval.models.workspace import Project
from agent_eval.services.case_workbench import categories as category_service
from agent_eval.services.case_workbench import fields as field_service
from agent_eval.services.case_workbench.exec_stats import (
    build_stat_values,
    refresh_case_execution_stat,
)
from agent_eval.services.io.excel import CUSTOM_FIELD_PREFIX, export_cases_xlsx, parse_excel

pytestmark = [pytest.mark.asyncio, pytest.mark.postgres_rls]

DEV_CODE = "ask-bill-dev"
PLAN_CODE = "ask-plan-dev"


def _suffix() -> str:
    return uuid.uuid4().hex[:8]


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
    return SimpleNamespace(**base)


def test_build_stat_values_filters_and_trend() -> None:
    now = datetime(2026, 12, 8, 12, 0, 0)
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
        _row(
            execution_id=2,
            passed=True,
            finished_at=now - timedelta(minutes=1),
            lucky_pass=True,
            answer_grading={"gates": {"safety": True, "behavior": True, "facts": False, "extras": True}},
        ),
        _row(execution_id=1, passed=True, finished_at=now - timedelta(minutes=2)),
    ]
    values = build_stat_values(rows, project_id=1, case_id=2, scope_key=0)
    assert values is not None
    assert values["last_execution_id"] == 3
    assert values["last_pass_flag"] is False
    assert values["pass_rate_20"] == pytest.approx(2 / 3, rel=1e-4)
    assert values["fail_streak"] == 1
    assert values["sample_count_20"] == 3
    assert values["trend"] == ["P", "P", "F"]
    assert values["last_gates_json"] == {
        "safety": True,
        "behavior": True,
        "facts": False,
        "extras": True,
    }


def test_mcp_case_summary_keeps_light_exec_stat_only_when_present() -> None:
    summary = summarize_case(
        {
            "id": 1,
            "code": "C-1",
            "name": "示例",
            "exec_stat": {
                "last_status": "FAIL",
                "pass_rate_20": 0.5,
                "env_scope_key": 0,
                "unknown_heavy_field": "x",
            },
        }
    )
    assert summary["exec_stat"]["last_status"] == "FAIL"
    assert "unknown_heavy_field" not in summary["exec_stat"]
    empty = summarize_case({"id": 2, "code": "C-2", "exec_stat": None})
    assert "exec_stat" not in empty


async def test_excel_round_trip_category_and_custom_columns() -> None:
    fields = [
        {
            "id": 1,
            "key": "business_line",
            "label": "业务线",
            "field_type": "SELECT",
            "required": False,
            "applies_to": "ALL",
            "show_in_list": True,
            "sort_order": 0,
            "is_system": False,
        }
    ]
    payload = export_cases_xlsx(
        [
            {
                "code": "C-1",
                "name": "示例",
                "case_type": "SINGLE",
                "category_path": "账单 / 退款",
                "custom_fields": {"business_line": "账单"},
            }
        ],
        fields,
    )
    records = parse_excel(payload, fields)
    assert records[0]["category_path"] == "账单 / 退款"
    assert records[0][f"{CUSTOM_FIELD_PREFIX}business_line"] == "账单"


async def test_category_move_cycle_and_delete_migration() -> None:
    projects = await _project_ids()
    project_id = projects[DEV_CODE]
    suffix = _suffix()
    created: list[int] = []
    case_id: int | None = None
    async with open_bypass_session() as db:
        try:
            root = await category_service.create_category(
                db,
                name=f"根-{suffix}",
                parent_id=None,
                project_id=project_id,
                operator="tester",
            )
            created.append(root.id)
            child = await category_service.create_category(
                db,
                name=f"子-{suffix}",
                parent_id=root.id,
                project_id=project_id,
                operator="tester",
            )
            created.append(child.id)
            target = await category_service.create_category(
                db,
                name=f"目标-{suffix}",
                parent_id=None,
                project_id=project_id,
                operator="tester",
            )
            created.append(target.id)

            with pytest.raises(ValidationError):
                await category_service.move_category(
                    db,
                    category_id=root.id,
                    target_parent_id=child.id,
                    project_id=project_id,
                    operator="tester",
                )
            moved = await category_service.move_category(
                db,
                category_id=child.id,
                target_parent_id=target.id,
                project_id=project_id,
                operator="tester",
            )
            assert moved.depth == 2
            assert moved.path.startswith(target.path)

            case = TestCase(
                project_id=project_id,
                code=f"ARCH010-{suffix}",
                name="分类迁移用例",
                case_type="SINGLE",
                query="测试",
                lineage_key=uuid.uuid4().hex,
            )
            db.add(case)
            await db.flush()
            case_id = case.id
            case.category_id = child.id
            await db.commit()

            with pytest.raises(ValidationError):
                await category_service.delete_category(
                    db,
                    category_id=child.id,
                    strategy=None,
                    project_id=project_id,
                    operator="tester",
                )
            result = await category_service.delete_category(
                db,
                category_id=child.id,
                strategy="move_target",
                target_category_id=target.id,
                project_id=project_id,
                operator="tester",
            )
            assert result["moved_cases"] == 1
            await db.refresh(case)
            assert case.category_id == target.id
        finally:
            if case_id is not None:
                await db.execute(delete(TestCase).where(TestCase.id == case_id))
            if created:
                await db.execute(
                    delete(CaseCategory).where(CaseCategory.id.in_(created))
                )
            await db.commit()


async def test_custom_field_whitelist_and_url_validation() -> None:
    projects = await _project_ids()
    project_id = projects[DEV_CODE]
    suffix = _suffix()
    async with open_bypass_session() as db:
        field = await field_service.create_field_definition(
            db,
            data={
                "key": f"url_{suffix}",
                "label": "官网",
                "field_type": "URL",
            },
            project_id=project_id,
            operator="tester",
        )
        try:
            with pytest.raises(ValidationError):
                await field_service.validate_custom_fields(
                    db, {"not_exists": "x"}, case_type="SINGLE"
                )
            with pytest.raises(ValidationError):
                await field_service.validate_custom_fields(
                    db, {field.key: "ftp://example.com"}, case_type="SINGLE"
                )
            cleaned = await field_service.validate_custom_fields(
                db, {field.key: "https://example.com/a"}, case_type="SINGLE"
            )
            assert cleaned[field.key].startswith("https://")
        finally:
            await db.execute(
                delete(CaseFieldDefinition).where(CaseFieldDefinition.id == field.id)
            )
            await db.commit()


async def test_exec_stat_excludes_sandbox_and_null_pass_flag() -> None:
    projects = await _project_ids()
    project_id = projects[DEV_CODE]
    suffix = _suffix()
    async with open_bypass_session() as db:
        environment_id = await db.scalar(
            select(Environment.id).where(Environment.project_id == project_id).limit(1)
        )
        case = TestCase(
            project_id=project_id,
            code=f"STAT-{suffix}",
            name="执行态聚合",
            case_type="SINGLE",
            query="测试",
            environment_id=environment_id,
            lineage_key=uuid.uuid4().hex,
        )
        db.add(case)
        await db.flush()
        now = datetime.now()
        executions = [
            ExecutionRecord(
                project_id=project_id,
                trace_uid=uuid.uuid4().hex,
                case_id=case.id,
                case_version=1,
                environment_id=environment_id,
                source="BATCH",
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
                source="SANDBOX",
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
                source="BATCH",
                status="ABORTED",
                pass_flag=None,
                started_at=now,
                finished_at=now,
            ),
        ]
        db.add_all(executions)
        await db.commit()
        try:
            await refresh_case_execution_stat(
                db,
                project_id=project_id,
                case_id=case.id,
                environment_id=environment_id,
            )
            stats = (
                await db.execute(
                    select(CaseExecutionStat).where(
                        CaseExecutionStat.case_id == case.id
                    )
                )
            ).scalars().all()
            scopes = {int(item.env_scope_key): item for item in stats}
            expected_scopes = {0, int(environment_id)} if environment_id else {0}
            assert set(scopes) == expected_scopes
            summary = scopes[0]
            assert summary.last_status == "FAIL"
            assert summary.sample_count_20 == 1
            assert float(summary.pass_rate_20 or 0) == 0.0
        finally:
            await db.execute(
                delete(CaseExecutionStat).where(CaseExecutionStat.case_id == case.id)
            )
            await db.execute(
                delete(ExecutionRecord).where(ExecutionRecord.case_id == case.id)
            )
            await db.execute(delete(TestCase).where(TestCase.id == case.id))
            await db.commit()


async def test_case_category_force_rls_cross_project_isolation() -> None:
    projects = await _project_ids()
    dev_id = projects[DEV_CODE]
    plan_id = projects[PLAN_CODE]
    suffix = _suffix()
    async with open_bypass_session() as db:
        category = CaseCategory(
            project_id=dev_id,
            name=f"RLS-{suffix}",
            path="",
            depth=1,
            created_by="tester",
            updated_by="tester",
        )
        db.add(category)
        await db.flush()
        category.path = f"/{category.id}/"
        await db.commit()
        category_id = category.id
    try:
        with project_context(dev_id, "DEV", bypass_rls=False):
            async with SessionLocal() as db:
                assert await db.get(CaseCategory, category_id) is not None
        with project_context(plan_id, "DEV", bypass_rls=False):
            async with SessionLocal() as db:
                assert await db.get(CaseCategory, category_id) is None
    finally:
        async with open_bypass_session() as db:
            await db.execute(delete(CaseCategory).where(CaseCategory.id == category_id))
            await db.commit()