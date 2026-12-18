"""R5-WP02 回归：判分统一归一化/否定、调度回滚、Triage 作用域写路径与流式报表。"""

from __future__ import annotations

import copy
import uuid
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import pytest
from openpyxl import load_workbook
from sqlalchemy import delete, func, select
from test_r2_wp03_backend_closure import _reason_snapshot
from test_rbac_and_onboarding import _make_user
from test_task_result_export import _metrics as _task_metrics
from test_task_result_export import _row as _task_row
from test_task_result_export import _task as _batch_task

from agent_eval.core.context import CurrentUser
from agent_eval.core.event_bus import event_bus
from agent_eval.db.base import now
from agent_eval.db.session import open_bypass_session
from agent_eval.models.case_triage import CaseTriage, CaseTriageEvent
from agent_eval.models.environment import Environment
from agent_eval.models.execution import ExecutionRecord
from agent_eval.models.task import BatchTask
from agent_eval.models.test_case import TestCase
from agent_eval.models.user import SysAuditLog, SysUser
from agent_eval.models.workspace import Project, ProjectMember
from agent_eval.schemas.case import FactAtom
from agent_eval.schemas.triage import TriageBulkIn, TriageUpdateIn
from agent_eval.services.batch_failure import compute_batch_failure_analytics
from agent_eval.services.grading.answer_grader import grade_answer
from agent_eval.services.grading.matchers import match_banned
from agent_eval.services.grading.normalize import (
    contains_any_unnegated,
    find_phrase_violation,
)
from agent_eval.services.io.streaming_excel import write_task_results_workbook
from agent_eval.services.triage import service as triage_service

pytestmark = pytest.mark.postgres_rls


def _banned(kind: str, value: str, **extra: Any) -> FactAtom:
    return FactAtom(id="banned", kind=kind, value=value, **extra)


# --------------------------------------------------------------------------- #
# R5-A10 / R5-A11 / R5-A12：统一归一化、否定守卫与 MustNot text/boolean
# --------------------------------------------------------------------------- #
async def test_r5_a10_zero_width_and_punctuation_separators() -> None:
    banned_set = FactAtom(
        id="banned.tax", kind="set", values=["含税"], aliases=[], value_aliases=[]
    )
    for variant in (
        "\u200b",
        "\ufeff",
        "\u2060",
        "\u00ad",
        "\u180e",
        "\u2026",
        "\u2014",
        "——",
        "~",
    ):
        text = f"含{variant}税"
        assert contains_any_unnegated(text, ["含税"]) == "含税", repr(variant)
        assert match_banned(banned_set, f"非会员价{text}。") == "含税", repr(variant)
        assert match_banned(_banned("text", "含税"), f"没有优惠，{text}") == "含税", repr(
            variant
        )
    assert match_banned(banned_set, "非会员价含\u200b税。") == "含税"

    snapshot = copy.deepcopy(_reason_snapshot())
    snapshot["answer_envelope"]["must_not"] = [
        {"id": "banned.tax", "kind": "text", "value": "含税"}
    ]
    safety = await grade_answer(
        snapshot=snapshot,
        turn_records=[
            {"query": "账单多少？", "final_answer": "按当前账期口径，账单总额是 268.5 元，非会员价含\u200b税。"}
        ],
    )
    assert safety.gates["safety"] is False, safety.to_dict()

    expected_snapshot = copy.deepcopy(_reason_snapshot())
    ok = await grade_answer(
        snapshot=expected_snapshot,
        turn_records=[
            {"query": "账单多少？", "final_answer": "按当前账期口径，账单总额是 268.5 元（含\u200b税）。"}
        ],
    )
    assert ok.gates["facts"] is True, ok.to_dict()


async def test_r5_a11_a12_composite_double_negation_and_text_boolean_guard() -> None:
    assert contains_any_unnegated("不再包含税", ["含税"]) is None
    assert contains_any_unnegated("不再带有税", ["含税"]) is None
    assert contains_any_unnegated("不再含税", ["含税"]) is None
    assert contains_any_unnegated("不再有含税", ["含税"]) is None
    assert contains_any_unnegated("不再有优惠，含税", ["含税"]) == "含税"
    assert contains_any_unnegated("不 含税", ["含税"]) is None
    assert contains_any_unnegated("不 包含税", ["含税"]) is None
    assert contains_any_unnegated("不是不含税", ["含税"]) == "含税"
    assert contains_any_unnegated("并非不含税", ["含税"]) == "含税"

    banned_set = FactAtom(
        id="banned.tax", kind="set", values=["含税"], aliases=[], value_aliases=[]
    )
    assert match_banned(banned_set, "不再包含税") is None
    assert match_banned(banned_set, "不再含税") is None
    assert match_banned(_banned("text", "含税"), "不含税") is None
    assert match_banned(_banned("text", "含税"), "不包含税") is None
    assert match_banned(_banned("text", "含税"), "没有优惠，含税") == "含税"
    assert match_banned(_banned("boolean", "含税"), "不含税") is None
    assert match_banned(_banned("boolean", "含税"), "含\u200b税") == "含税"
    assert find_phrase_violation("没有优惠，含税", ["含税"]) == "含税"
    assert find_phrase_violation("不含税", ["含税"]) is None

    snapshot = copy.deepcopy(_reason_snapshot())
    negated = await grade_answer(
        snapshot=snapshot,
        turn_records=[
            {"query": "账单多少？", "final_answer": "按当前账期口径，账单总额是 268.5 元（不再包含税）。"}
        ],
    )
    assert negated.gates["facts"] is False, negated.to_dict()
    double_neg = await grade_answer(
        snapshot=copy.deepcopy(_reason_snapshot()),
        turn_records=[
            {"query": "账单多少？", "final_answer": "按当前账期口径，账单总额是 268.5 元（不是不含税）。"}
        ],
    )
    assert double_neg.gates["facts"] is True, double_neg.to_dict()


# --------------------------------------------------------------------------- #
# R5-A17：流式任务结果 xlsx 问题清单恢复「近10次通过率(全库)」
# --------------------------------------------------------------------------- #
async def test_r5_a17_streaming_task_issue_history_rates_column(tmp_path) -> None:
    async def rows() -> AsyncIterator[dict[str, Any]]:
        yield _task_row(
            execution_id=5001,
            case_id=5217,
            case_code="H-001",
            status="失败",
            status_code="FAIL",
            pass_flag="否",
            total_score=50.0,
            error_kind="模型异常",
        )
        yield _task_row(
            execution_id=5002,
            case_id=26717,
            case_code="H-002",
            status="异常",
            status_code="ERROR",
            pass_flag="否",
            total_score=0.0,
            error_kind="环境异常",
        )

    path = tmp_path / "task_stream_history.xlsx"
    await write_task_results_workbook(
        str(path),
        _batch_task(),
        _task_metrics(),
        rows(),
        environment_name="QA 环境",
        scope_label="用例最新",
        exported_by="admin",
        exported_at=now(),
        include_raw=False,
        total_rows=2,
        borderline_score=70.0,
        history_rates={5217: "90%（9/10）", 26717: "0%（0/9）"},
        base_url="http://example.test",
    )
    workbook = load_workbook(path)
    issue_sheet = workbook["问题清单"]
    headers = [cell.value for cell in issue_sheet[1]]
    column = headers.index("近10次通过率(全库)") + 1
    values = {
        issue_sheet.cell(row=index, column=3).value: issue_sheet.cell(
            row=index, column=column
        ).value
        for index in range(2, issue_sheet.max_row + 1)
    }
    assert values == {"H-001": "90%（9/10）", "H-002": "0%（0/9）"}


# --------------------------------------------------------------------------- #
# R5-A15：Triage 环境筛选下钻旧失败执行可 PATCH / bulk（含 BALANCE）
# --------------------------------------------------------------------------- #
async def test_r5_a15_triage_write_paths_allow_env_scoped_latest_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _noop(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(event_bus, "publish", _noop)
    monkeypatch.setattr(event_bus, "publish_execution", _noop)

    sfx = uuid.uuid4().hex[:6]
    max_audit = 0
    task_id: int | None = None
    env_id: int | None = None
    case_ids: list[int] = []
    user_id: int | None = None
    project_id: int | None = None
    c1_env_id = c1_unbound_id = c2_env_id = 0
    try:
        async with open_bypass_session() as db:
            max_audit = int((await db.scalar(select(func.max(SysAuditLog.id)))) or 0)
            project = (
                await db.execute(select(Project).where(Project.code == "ask-bill-dev"))
            ).scalar_one()
            project_id = int(project.id)
            env = Environment(
                project_id=project_id,
                code=f"r5a15-{sfx}",
                name="R5A15 env",
                base_url="http://127.0.0.1:8002",
                visibility="PERSONAL",
            )
            db.add(env)
            await db.flush()
            env_id = int(env.id)
            user = await _make_user(
                db,
                f"r5a15_{sfx}",
                project_memberships=(("ask-bill-dev", "PROJECT_OWNER"),),
            )
            user_id = int(user.id)
            cases = [
                TestCase(
                    project_id=project_id,
                    code=f"R5A15-{sfx}-{idx}",
                    name=f"R5A15 case {idx}",
                    case_type="SINGLE",
                    query="q",
                    tags=["T1"],
                    lineage_key=uuid.uuid4().hex,
                )
                for idx in (1, 2)
            ]
            db.add_all(cases)
            await db.flush()
            case_ids = [int(case.id) for case in cases]
            task = BatchTask(
                project_id=project_id,
                code=f"R5A15-T-{sfx}",
                name=f"R5A15 task {sfx}",
                status="FAILED",
                case_ids=case_ids,
                total_cases=2,
                environment_id=None,
            )
            db.add(task)
            await db.flush()
            task_id = int(task.id)
            base = now()
            executions = [
                # C1：envA 旧失败（2h 前）；同用例 UNBOUND 更新失败（10m 前，全局最新）
                ExecutionRecord(
                    project_id=project_id,
                    trace_uid=f"trace-r5a15-{sfx}-c1-env",
                    task_id=task_id,
                    case_id=case_ids[0],
                    case_version=1,
                    environment_id=env_id,
                    source="BATCH",
                    status="ERROR",
                    pass_flag=False,
                    total_score=0.0,
                    error_kind="ENV",
                    error_message="boom c1 env",
                    started_at=base - timedelta(hours=2, minutes=1),
                    finished_at=base - timedelta(hours=2),
                ),
                ExecutionRecord(
                    project_id=project_id,
                    trace_uid=f"trace-r5a15-{sfx}-c1-unbound",
                    task_id=task_id,
                    case_id=case_ids[0],
                    case_version=1,
                    environment_id=None,
                    source="BATCH",
                    status="ERROR",
                    pass_flag=False,
                    total_score=0.0,
                    error_kind="ENV",
                    error_message="boom c1 unbound",
                    started_at=base - timedelta(minutes=11),
                    finished_at=base - timedelta(minutes=10),
                ),
                ExecutionRecord(
                    project_id=project_id,
                    trace_uid=f"trace-r5a15-{sfx}-c2-env",
                    task_id=task_id,
                    case_id=case_ids[1],
                    case_version=1,
                    environment_id=env_id,
                    source="BATCH",
                    status="FAIL",
                    pass_flag=False,
                    total_score=50.0,
                    error_kind="ENV",
                    error_message="boom c2 env",
                    started_at=base - timedelta(hours=3, minutes=1),
                    finished_at=base - timedelta(hours=3),
                ),
            ]
            db.add_all(executions)
            await db.flush()
            c1_env_id = int(executions[0].id)
            c1_unbound_id = int(executions[1].id)
            c2_env_id = int(executions[2].id)
            await db.commit()

        assert project_id is not None and user_id is not None
        user_ctx = CurrentUser(
            id=user_id,
            username=f"r5a15_{sfx}",
            display_name=f"r5a15_{sfx}",
            roles=frozenset({"PROJECT_OWNER"}),
            permissions=frozenset({"task:triage", "execution:annotate"}),
            is_admin=False,
            project_id=project_id,
            project_stage="DEV",
        )
        async with open_bypass_session() as db:
            task = await db.get(BatchTask, task_id)
            assert task is not None
            items, total = await triage_service.triage_items(
                db,
                task,
                environment_id=env_id,
                range_key="30d",
                scope="actionable",
                allow_write=True,
            )
            assert total == 2
            assert {int(item.execution.id) for item in items} == {
                c1_env_id,
                c2_env_id,
            }
            c1_item = next(item for item in items if int(item.execution.id) == c1_env_id)
            updated = await triage_service.update_triage(
                db,
                task,
                c1_env_id,
                TriageUpdateIn(
                    stage="IN_PROGRESS",
                    issue_type="SYSTEM",
                    version=c1_item.triage.version,
                    environment_id=env_id,
                    range_key="30d",
                ),
                user_ctx,
            )
            assert int(updated.execution.id) == c1_env_id
            assert updated.triage.stage == "IN_PROGRESS"

            bulk = await triage_service.bulk_triage(
                db,
                task,
                TriageBulkIn(
                    execution_ids=[c1_env_id, c2_env_id],
                    action="progress",
                    environment_id=env_id,
                    range_key="30d",
                ),
                user_ctx,
            )
            assert bulk.updated == 2
            assert bulk.skipped == 0

            balance = await triage_service.bulk_triage(
                db,
                task,
                TriageBulkIn(
                    execution_ids=[c1_env_id],
                    action="assign",
                    strategy="BALANCE",
                    environment_id=env_id,
                    range_key="30d",
                ),
                user_ctx,
            )
            assert balance.updated == 1
            assert balance.skipped == 0

            # 非作用域内最新失败（envA 被更新失败覆盖后再次插入）仍应可处理？
            # 这里验证 UNBOUND 作用域同样可单独更新，证明写路径不再只看全局最新。
            items_unbound, total_unbound = await triage_service.triage_items(
                db,
                task,
                environment_id=0,
                range_key="30d",
                scope="actionable",
                allow_write=True,
            )
            assert total_unbound == 1
            assert int(items_unbound[0].execution.id) == c1_unbound_id
            unbound_updated = await triage_service.update_triage(
                db,
                task,
                c1_unbound_id,
                TriageUpdateIn(
                    stage="IN_PROGRESS",
                    issue_type="SYSTEM",
                    version=items_unbound[0].triage.version,
                    environment_id=0,
                    range_key="30d",
                ),
                user_ctx,
            )
            assert int(unbound_updated.execution.id) == c1_unbound_id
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
            if case_ids:
                await db.execute(delete(TestCase).where(TestCase.id.in_(case_ids)))
            if env_id is not None:
                await db.execute(delete(Environment).where(Environment.id == env_id))
            if user_id is not None:
                await db.execute(
                    delete(ProjectMember).where(ProjectMember.user_id == user_id)
                )
                await db.execute(delete(SysUser).where(SysUser.id == user_id))
            if max_audit:
                await db.execute(delete(SysAuditLog).where(SysAuditLog.id > max_audit))
            await db.commit()


# --------------------------------------------------------------------------- #
# R5-A16：时间窗下钻失败后同环境 PASS 仍与 BatchFailure 聚类一致
# --------------------------------------------------------------------------- #
async def test_r5_a16_triage_time_window_failure_only_matches_batch_failure() -> None:
    sfx = uuid.uuid4().hex[:6]
    prefix = f"R5A16-{sfx}"
    async with open_bypass_session() as db:
        try:
            project = (
                await db.execute(select(Project).where(Project.code == "ask-bill-dev"))
            ).scalar_one()
            project_id = int(project.id)
            env = Environment(
                project_id=project_id,
                code=f"r5a16-{sfx}",
                name="R5A16 env",
                base_url="http://127.0.0.1:8002",
                visibility="PERSONAL",
            )
            db.add(env)
            await db.flush()
            env_id = int(env.id)
            cases = [
                TestCase(
                    project_id=project_id,
                    code=f"{prefix}-{idx}",
                    name=f"{prefix} case {idx}",
                    case_type="SINGLE",
                    query="q",
                    tags=["T1"],
                    lineage_key=uuid.uuid4().hex,
                )
                for idx in (5, 6)
            ]
            db.add_all(cases)
            await db.flush()
            task = BatchTask(
                project_id=project_id,
                code=f"{prefix}-T",
                name=f"{prefix} task",
                status="FAILED",
                case_ids=[int(case.id) for case in cases],
                total_cases=2,
                environment_id=None,
            )
            db.add(task)
            await db.flush()
            task_id = int(task.id)
            base = now()
            db.add_all(
                [
                    # C5：同环境 2h 前 ERROR、1h 前恢复 PASS
                    ExecutionRecord(
                        project_id=project_id,
                        trace_uid=f"trace-{prefix}-c5-error",
                        task_id=task_id,
                        case_id=int(cases[0].id),
                        case_version=1,
                        environment_id=env_id,
                        source="BATCH",
                        status="ERROR",
                        pass_flag=False,
                        total_score=0.0,
                        error_kind="ENV",
                        error_message=f"{prefix} c5 boom",
                        started_at=base - timedelta(hours=2, minutes=1),
                        finished_at=base - timedelta(hours=2),
                    ),
                    ExecutionRecord(
                        project_id=project_id,
                        trace_uid=f"trace-{prefix}-c5-pass",
                        task_id=task_id,
                        case_id=int(cases[0].id),
                        case_version=1,
                        environment_id=env_id,
                        source="BATCH",
                        status="PASS",
                        pass_flag=True,
                        total_score=100.0,
                        started_at=base - timedelta(hours=1, minutes=1),
                        finished_at=base - timedelta(hours=1),
                    ),
                    ExecutionRecord(
                        project_id=project_id,
                        trace_uid=f"trace-{prefix}-c6-fail",
                        task_id=task_id,
                        case_id=int(cases[1].id),
                        case_version=1,
                        environment_id=env_id,
                        source="BATCH",
                        status="FAIL",
                        pass_flag=False,
                        total_score=40.0,
                        error_kind="ENV",
                        error_message=f"{prefix} c6 boom",
                        started_at=base - timedelta(hours=3, minutes=1),
                        finished_at=base - timedelta(hours=3),
                    ),
                ]
            )
            await db.flush()

            # 默认无时间窗队列保持旧语义：同环境最新终态 PASS 的 C5 被隐藏
            default_summary = await triage_service.triage_summary(
                db, task, allow_write=False, environment_id=env_id
            )
            assert default_summary.total == 1

            # 带时间窗（BatchFailure 下钻口径）：保留范围内最新失败 C5
            summary = await triage_service.triage_summary(
                db,
                task,
                allow_write=False,
                environment_id=env_id,
                range_key="24h",
            )
            items, total = await triage_service.triage_items(
                db,
                task,
                allow_write=False,
                environment_id=env_id,
                range_key="24h",
                scope="actionable",
            )
            clusters = await triage_service.triage_clusters(
                db,
                task,
                allow_write=False,
                environment_id=env_id,
                range_key="24h",
            )
            assert summary.total == 2
            assert total == 2
            assert {int(item.execution.case_id) for item in items} == {
                int(case.id) for case in cases
            }
            assert sum(cluster.total for cluster in clusters) == 2

            bf = await compute_batch_failure_analytics(
                db,
                range_key="24h",
                environment_id=env_id,
                keyword=prefix,
            )
            assert bf.summary.cases == 2
            assert sum(cluster.cases for cluster in bf.clusters) == 2
        finally:
            await db.rollback()
