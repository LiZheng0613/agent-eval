"""DEEP_LOGIC_AUDIT_REPORT 修复 · Wave 2 复现测试：执行状态与统计口径大一统。

覆盖：D2-02 / D2-03 / D4-01 / D4-02 / D4-03 / D4-05。
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta
from types import SimpleNamespace
from typing import Any, Self

import httpx
import pytest
from sqlalchemy import delete, select, update

from agent_eval.core.config import settings
from agent_eval.core.context import project_context
from agent_eval.db.base import now
from agent_eval.db.session import SessionLocal, open_bypass_session
from agent_eval.main import app
from agent_eval.models.candidate import CaseCandidate  # noqa: F401  (确保模型注册)
from agent_eval.models.case_workbench import CaseExecutionStat
from agent_eval.models.enums import ExecutionStatus
from agent_eval.models.execution import ExecutionRecord
from agent_eval.models.task import BatchTask
from agent_eval.models.test_case import TestCase as CaseModel
from agent_eval.models.workspace import Project
from agent_eval.services.case_workbench.exec_stats import refresh_case_execution_stat
from agent_eval.services.engine import queue as queue_module
from agent_eval.services.engine.judge import _validate_judge_payload, coerce_judgement
from agent_eval.services.engine.scheduler import scheduler
from agent_eval.services.engine.state_machine import EXECUTION_FINISHED_STATUSES
from agent_eval.services.io.execution_excel import build_issue_rows
from agent_eval.services.llm.client import LLMError

pytestmark = pytest.mark.asyncio

DEV_CODE = "ask-bill-dev"


class _ExecFixture:
    """一个用例 + 一个任务 + 可控的执行记录（项目 ask-cause-dev）。"""

    def __init__(self) -> None:
        self.project_id: int | None = None
        self.case_id: int | None = None
        self.case_code: str | None = None
        self.task_id: int | None = None
        self.execution_ids: list[int] = []

    async def setup(self, *, task_status: str = "COMPLETED", case_code: str | None = None) -> None:
        stamp = uuid.uuid4().hex[:8]
        self.case_code = case_code or f"R3W2-{stamp}"
        async with open_bypass_session() as db:
            project = (
                await db.execute(select(Project).where(Project.code == DEV_CODE))
            ).scalar_one()
            self.project_id = int(project.id)
            case = CaseModel(
                project_id=self.project_id,
                code=self.case_code,
                name="R3 Wave2 用例",
                case_type="SINGLE",
                status="ACTIVE",
                current_version=1,
            )
            db.add(case)
            await db.flush()
            self.case_id = int(case.id)
            task = BatchTask(
                project_id=self.project_id,
                code=f"R3W2-T-{stamp}",
                name="R3 Wave2 任务",
                status=task_status,
                control_state="FINISHED" if task_status == "COMPLETED" else task_status,
                case_ids=[self.case_id],
                total_cases=1,
                concurrency=1,
            )
            db.add(task)
            await db.flush()
            self.task_id = int(task.id)
            await db.commit()

    async def add_execution(
        self,
        *,
        status: str,
        pass_flag: bool | None = None,
        grading_mode: str = "LEGACY",
        finished: bool | None = None,
    ) -> int:
        if finished is None:
            finished = status not in {"QUEUED", "RUNNING", "PENDING"}
        async with open_bypass_session() as db:
            record = ExecutionRecord(
                project_id=self.project_id,
                project_stage="DEV",
                trace_uid=str(uuid.uuid4()),
                task_id=self.task_id,
                case_id=self.case_id,
                case_version=1,
                source="BATCH",
                status=status,
                pass_flag=pass_flag,
                grading_mode=grading_mode,
                attempt_no=1,
                started_at=now() - timedelta(seconds=5),
                finished_at=now() if finished else None,
            )
            db.add(record)
            await db.commit()
            self.execution_ids.append(int(record.id))
            return int(record.id)

    async def execution(self, execution_id: int) -> ExecutionRecord:
        async with open_bypass_session() as db:
            record = await db.get(ExecutionRecord, execution_id)
            assert record is not None
            await db.refresh(record)
            return record

    async def stat(self) -> CaseExecutionStat | None:
        async with open_bypass_session() as db:
            return (
                await db.execute(
                    select(CaseExecutionStat).where(CaseExecutionStat.case_id == self.case_id)
                )
            ).scalars().first()

    async def teardown(self) -> None:
        async with open_bypass_session() as db:
            if self.case_id is not None:
                await db.execute(
                    delete(CaseExecutionStat).where(CaseExecutionStat.case_id == self.case_id)
                )
                await db.execute(delete(CaseModel).where(CaseModel.id == self.case_id))
            if self.task_id is not None:
                await db.execute(
                    delete(ExecutionRecord).where(ExecutionRecord.task_id == self.task_id)
                )
                await db.execute(delete(BatchTask).where(BatchTask.id == self.task_id))
            await db.commit()


# ---------------------------------------------------------------------- #
# D2-02：孤儿收口写 pass_flag=None；趋势 / 历史导出排除 ABORTED
# ---------------------------------------------------------------------- #
async def test_d2_02_orphan_closure_writes_aborted_with_null_pass_flag() -> None:
    fx = _ExecFixture()
    try:
        await fx.setup(task_status="COMPLETED")
        exec_id = await fx.add_execution(status="QUEUED")
        await scheduler.close_orphaned_executions()
        record = await fx.execution(exec_id)
        assert record.status == ExecutionStatus.ABORTED.value
        assert record.pass_flag is None, "人工 / 系统终止不是被测 Agent 失败，pass_flag 必须为 NULL（AUDIT-022）"
    finally:
        await fx.teardown()


async def _case_trend(case_id: int) -> Any:
    from agent_eval.api.v1.cases import case_trend

    async with open_bypass_session() as db:
        return await case_trend(case_id, db=db)


async def test_d2_02_case_trend_excludes_aborted_rows() -> None:
    fx = _ExecFixture()
    try:
        await fx.setup()
        await fx.add_execution(status="PASS", pass_flag=True)
        # 历史数据：经旧版孤儿收口写出的 ABORTED + pass_flag=False
        await fx.add_execution(status="ABORTED", pass_flag=False)
        trend = await _case_trend(fx.case_id)
        assert trend.pass_rate == 100.0
        assert trend.points[1].status == ExecutionStatus.ABORTED.value
        assert trend.points[1].pass_flag is False, "趋势点保留原始数据，仅统计口径排除"
    finally:
        await fx.teardown()


def test_d2_02_case_history_summary_excludes_aborted_rows() -> None:
    from test_case_history_export import _history_rows

    from agent_eval.services.io.case_history_report import summarize_case_history

    rows = [dict(item) for item in _history_rows()]
    aborted = dict(rows[0])
    aborted.update({"status_code": "ABORTED", "status": "已终止", "pass_flag": "否"})
    summary = summarize_case_history([*rows, aborted])
    assert summary["fail_count"] == sum(
        1 for row in rows if row.get("pass_flag") == "否"
    ), "ABORTED 行不得计入失败数"
    baseline = summarize_case_history(rows)
    assert summary["pass_rate"] == baseline["pass_rate"]
    assert summary["pass_count"] == baseline["pass_count"]


# ---------------------------------------------------------------------- #
# D2-03：工作台 ERROR 桶按 last_status 推导
# ---------------------------------------------------------------------- #
async def test_d2_03_exec_status_expression_derives_error_from_last_status() -> None:
    from sqlalchemy.dialects import postgresql

    from agent_eval.models.case_workbench import CaseExecutionStat
    from agent_eval.services.case_workbench.exec_stats import exec_status_sql

    # 执行器对 ERROR / MAX_TURNS_EXCEEDED / REPETITION_ABORT 一律写 pass_flag=False，
    # last_pass_flag 永远不为 NULL：ERROR 分支必须按 last_status 推导，并兼容 NULL。
    expr = exec_status_sql(CaseExecutionStat)
    compiled = " ".join(
        str(expr.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})).split()
    )
    assert "'ERROR'" in compiled and "MAX_TURNS_EXCEEDED" in compiled
    assert "last_pass_flag IS NULL" in compiled
    assert "'FAIL'" in compiled and "'PASS'" in compiled and "'FLAKY'" in compiled and "'NEVER'" in compiled


async def _admin_headers(client: httpx.AsyncClient, project_id: int) -> dict:
    resp = await client.post(
        "/auth/login",
        json={"username": settings.admin_username, "password": settings.admin_password},
    )
    assert resp.status_code == 200, resp.text
    return {
        "Authorization": f"Bearer {resp.json()['access_token']}",
        "X-Project-Id": str(project_id),
    }


async def test_d2_03_error_cases_are_filterable_and_faceted() -> None:
    from test_arch010_workbench_v2 import _project_ids, _project_info

    from agent_eval.api.v1.case_workbench import get_case_facets
    from agent_eval.api.v1.cases import _apply_case_workbench_filters

    projects = await _project_ids()
    project_id = projects[DEV_CODE]
    project = await _project_info(project_id)
    suffix = uuid.uuid4().hex[:8]
    async with open_bypass_session() as db:
        case = CaseModel(
            project_id=project_id,
            code=f"R3-ERR-{suffix}",
            name=f"异常态 {suffix}",
            case_type="SINGLE",
            query="测试",
            lineage_key=uuid.uuid4().hex,
        )
        db.add(case)
        await db.flush()
        # 与执行器 _mark_error 实际写入一致：ERROR + pass_flag=False
        db.add(
            CaseExecutionStat(
                project_id=project_id,
                case_id=case.id,
                env_scope_key=0,
                last_execution_id=1,
                last_status="ERROR",
                last_pass_flag=False,
                sample_count_20=1,
                fail_streak=1,
                trend=["F"],
            )
        )
        await db.commit()
        case_id = int(case.id)
    try:
        with project_context(project_id, "DEV", bypass_rls=False):
            async with SessionLocal() as scoped:
                facets = await get_case_facets(facet_field="exec_status", db=scoped, project=project)
        error_bucket = next((item for item in facets.items if item.value == "ERROR"), None)
        assert error_bucket is not None and error_bucket.count >= 1
        # ERROR 用例不得再被计入 FAIL 桶
        async with open_bypass_session() as db:
            conditions = [
                CaseModel.project_id == project_id,
                CaseModel.deleted_at.is_(None),
                CaseModel.code == f"R3-ERR-{suffix}",
            ]
            stat, join = await _apply_case_workbench_filters(
                db,
                conditions,
                case_tier=None,
                risk_level=None,
                exec_env_id=None,
                exec_status="FAIL",
                lucky_pass_only=False,
                custom_filters=None,
            )
            fail_hits = (
                await db.execute(
                    select(CaseModel.id).select_from(CaseModel).outerjoin(stat, join).where(*conditions)
                )
            ).scalars().all()
            assert fail_hits == [], "ERROR 用例不应出现在 FAIL 过滤结果中"
    finally:
        async with open_bypass_session() as db:
            await db.execute(delete(CaseExecutionStat).where(CaseExecutionStat.case_id == case_id))
            await db.execute(delete(CaseModel).where(CaseModel.id == case_id))
            await db.commit()


# ---------------------------------------------------------------------- #
# D4-01：多轮报表稳定性页与问题清单排除 ABORTED
# ---------------------------------------------------------------------- #
def test_d4_01_case_stability_excludes_aborted_round() -> None:
    from test_multi_round_report import _metrics, _row, _task

    from agent_eval.services.io.multi_round_report import RoundData, compute_case_stability

    rounds = []
    for seq, status in enumerate(("PASS", "ABORTED", "PASS"), start=1):
        row = _row(1, "PASS" if status == "PASS" else "FAIL", 90.0 if status == "PASS" else 0.0)
        row["status_code"] = status
        row["pass_flag"] = "是" if status == "PASS" else None
        rounds.append(
            RoundData(task=_task(seq), metrics=_metrics(1 if status == "PASS" else 0, 0), rows=[row], chain_index=1, round_seq=seq)
        )
    stability = compute_case_stability(rounds)[0]
    assert stability.measured == 2, "ABORTED 轮次不得进入稳定性分母"
    assert stability.rate == 100.0
    assert stability.level == "稳定通过"
    assert stability.flaky is False
    assert stability.regression == 0 and stability.recovery == 0


def test_d4_01_issue_rows_exclude_aborted_executions() -> None:
    rows = [
        {"status_code": "ABORTED", "pass_flag": None, "priority": "P1", "case_code": "A"},
        {"status_code": "FAIL", "pass_flag": "否", "priority": "P1", "case_code": "B"},
    ]
    issue_rows = build_issue_rows([dict(row) for row in rows])
    assert len(issue_rows) == 1, "人工终止不是问题，不应进入问题清单"
    assert "B" in {str(cell) for cell in issue_rows[0]}


# ---------------------------------------------------------------------- #
# D4-02：/stats/overview 与 /stats/batch-failures 分母收口为 EXECUTION_FINISHED_STATUSES
# ---------------------------------------------------------------------- #
async def test_d4_02_stats_overview_denominator_excludes_aborted_and_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agent_eval.api.v1.stats as stats_module

    async def _no_cache(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(stats_module, "_stats_cache_key", _no_cache)
    async with open_bypass_session() as db:
        project_id = int(
            (await db.execute(select(Project.id).where(Project.code == DEV_CODE))).scalar_one()
        )
    fx = _ExecFixture()
    try:
        await fx.setup()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as client:
            headers = await _admin_headers(client, project_id)
            before = (
                await client.get("/stats/overview", params={"all_time": "true"}, headers=headers)
            ).json()
            for _ in range(5):
                await fx.add_execution(status="PASS", pass_flag=True, grading_mode="ANSWER_CONTRACT")
            for _ in range(3):
                await fx.add_execution(status="FAIL", pass_flag=False, grading_mode="ANSWER_CONTRACT")
            for _ in range(2):
                await fx.add_execution(status="ABORTED", pass_flag=None, grading_mode="ANSWER_CONTRACT")
            await fx.add_execution(status="RUNNING", grading_mode="ANSWER_CONTRACT")
            after = (
                await client.get("/stats/overview", params={"all_time": "true"}, headers=headers)
            ).json()
        assert after["execution_total"] - before["execution_total"] == 8, (
            "分母应只含已判定终态（5 PASS + 3 FAIL），排除 2 ABORTED 与 1 RUNNING"
        )
        assert after["passed"] - before["passed"] == 5
    finally:
        await fx.teardown()


async def test_d4_02_batch_failure_rate_denominator_excludes_aborted() -> None:
    from agent_eval.services.batch_failure import _summary_values

    fx = _ExecFixture()
    try:
        await fx.setup()
        for _ in range(3):
            await fx.add_execution(status="FAIL", pass_flag=False)
        for _ in range(2):
            await fx.add_execution(status="PASS", pass_flag=True)
        for _ in range(2):
            await fx.add_execution(status="ABORTED", pass_flag=None)
        async with open_bypass_session() as db:
            # 用用例编号作关键词，把统计范围限定在本夹具的执行记录内
            summary = await _summary_values(
                db,
                since=now() - timedelta(days=1),
                until=now() + timedelta(days=1),
                environment_id=None,
                issue_types=[],
                keyword=fx.case_code,
            )
        assert summary["failures"] == 3
        assert summary["failure_rate"] == round(3 / 5 * 100, 2), "分母应为 3 FAIL + 2 PASS = 5"
    finally:
        await fx.teardown()


def test_d4_02_finished_statuses_exclude_aborted_and_match_failure_denominator() -> None:
    from agent_eval.services.batch_failure import TERMINAL_STATUSES

    assert set(TERMINAL_STATUSES) == set(EXECUTION_FINISHED_STATUSES)
    assert ExecutionStatus.ABORTED.value not in TERMINAL_STATUSES


# ---------------------------------------------------------------------- #
# D4-03：Worker 队列侧错误收口补写 pass_flag / termination_status 并刷新读模型
# ---------------------------------------------------------------------- #
async def test_d4_03_mark_execution_error_writes_pass_flag_and_refreshes_stat() -> None:
    from agent_eval.models.enums import TerminationStatus


    fx = _ExecFixture()
    try:
        await fx.setup(task_status="RUNNING")
        await fx.add_execution(status="PASS", pass_flag=True)
        async with open_bypass_session() as db:
            await refresh_case_execution_stat(
                db, project_id=fx.project_id, case_id=fx.case_id, environment_id=None
            )
            await db.commit()
        assert (await fx.stat()).last_status == "PASS"
        exec_id = await fx.add_execution(status="RUNNING")
        assert await queue_module._mark_execution_error(exec_id, kind="HARD_TIMEOUT", message="超时") is True
        record = await fx.execution(exec_id)
        assert record.status == ExecutionStatus.ERROR.value
        assert record.error_kind == "HARD_TIMEOUT"
        assert record.pass_flag is False, "与调试 / 执行器路径一致：ERROR 终态 pass_flag=False"
        assert record.termination_status == TerminationStatus.ERROR.value
        stat = await fx.stat()
        assert stat is not None and stat.last_status == ExecutionStatus.ERROR.value
        assert stat.fail_streak == 1
    finally:
        await fx.teardown()


async def test_d4_03_worker_lost_closure_writes_pass_flag() -> None:
    fx = _ExecFixture()
    try:
        await fx.setup(task_status="RUNNING")
        exec_id = await fx.add_execution(status="RUNNING")
        async with open_bypass_session() as db:
            await db.execute(
                update(ExecutionRecord)
                .where(ExecutionRecord.id == exec_id)
                .values(lease_until=now() - timedelta(minutes=5), reclaim_count=99)
            )
            await db.commit()
        await queue_module.reclaim_orphans(max_reclaims=1)
        record = await fx.execution(exec_id)
        assert record.status == ExecutionStatus.ERROR.value
        assert record.error_kind == "WORKER_LOST"
        assert record.pass_flag is False
        assert record.termination_status == "ERROR"
    finally:
        await fx.teardown()


async def test_d4_03_worker_cancel_keeps_null_pass_flag() -> None:
    """Worker 进程退出 / 外部取消（kind=ABORTED）是基础设施中断，不计为用例失败（AUDIT-022）。"""
    fx = _ExecFixture()
    try:
        await fx.setup(task_status="RUNNING")
        await fx.add_execution(status="PASS", pass_flag=True)
        exec_id = await fx.add_execution(status="RUNNING")
        assert await queue_module._mark_execution_error(
            exec_id, kind="ABORTED", message="Worker 被取消，执行中断"
        )
        record = await fx.execution(exec_id)
        assert record.status == ExecutionStatus.ERROR.value
        assert record.pass_flag is None
        stat = await fx.stat()
        assert stat is not None and stat.last_status == "PASS", "取消中断不得污染用例执行态"
    finally:
        await fx.teardown()


# ---------------------------------------------------------------------- #
# D4-05：裁判校验器与 coerce_judgement 对仅含 pass 的回复契约统一
# ---------------------------------------------------------------------- #
def test_d4_05_validator_rejects_pass_only_reply() -> None:
    assert _validate_judge_payload({"pass": True, "reason": "回答正确"}) is not None
    assert _validate_judge_payload({"pass": True, "total_score": 92}) is None
    assert _validate_judge_payload({"pass": False, "dimension_scores": {"data_accuracy": 0}}) is None


def test_d4_05_coerce_judgement_keeps_red_line_for_real_zero_scores() -> None:
    passed, total, dimensions, tags, _reason, notes = coerce_judgement(
        {"pass": True, "dimension_scores": {"data_accuracy": 0}},
        termination_status="COMPLETED",
        threshold=60,
    )
    assert passed is False and "数值错误/数据幻觉" in tags


def test_d4_05_judge_one_pass_only_reply_triggers_format_retry_then_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "llm_json_retry_backoff_seconds", 0.0)

    class FakeClient:
        def __init__(self, model: Any) -> None:
            self.model = model
            self.calls = 0

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *exc_info: object) -> None:
            return None

        async def chat(self, messages: Any, **kwargs: Any) -> Any:
            self.calls += 1
            return SimpleNamespace(
                content='{"pass": true, "reason": "回答正确"}',
                prompt_tokens=1,
                completion_tokens=1,
            )

    from agent_eval.services.engine import judge as judge_module

    monkeypatch.setattr(judge_module, "LLMClient", FakeClient)
    model = SimpleNamespace(id=11, name="仅 pass 裁判", model_name="mock/judge-pass")
    with pytest.raises(LLMError):
        asyncio.run(
            judge_module._judge_one(
                model,  # type: ignore[arg-type]
                "评分",
                termination_status="COMPLETED",
                threshold=60,
                temperature=None,
            )
        )
