"""DEEP_LOGIC_AUDIT_REPORT 修复 · Wave 1 复现测试。

覆盖：D1-01 / D1-02 / D1-03 / D1-04 / D1-05 / D2-01 / D3-05 / D4-04 / D5-01 / D5-02 / S-09。
每条用例在修复前必须失败（Red），修复后通过（Green）。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Any, Self
from zoneinfo import ZoneInfo

import httpx
import pytest
from sqlalchemy import delete, select
from test_case_flow_promotion import cleanup, operator, projects, reviewer  # noqa: F401
from test_rbac_and_onboarding import rbac_world  # noqa: F401

from agent_eval.core.config import settings
from agent_eval.core.context import CurrentUser
from agent_eval.core.permissions import ALL_PERMISSION_CODES
from agent_eval.core.schedule_time import compute_next_run
from agent_eval.db.base import now
from agent_eval.db.session import SessionLocal, open_bypass_session
from agent_eval.main import app
from agent_eval.models.approval import ApprovalRequest
from agent_eval.models.enums import TaskStatus
from agent_eval.models.execution import ExecutionRecord
from agent_eval.models.notification import NotificationDelivery, NotificationEvent
from agent_eval.models.prompt_template import PromptTemplate
from agent_eval.models.task import BatchTask
from agent_eval.models.task_retry import CaseRetryRequest
from agent_eval.models.test_case import TestCase
from agent_eval.models.test_case import TestCaseRevision as TestCaseRevisionModel
from agent_eval.models.user import SysUser
from agent_eval.services.approvals import ApprovalService
from agent_eval.services.engine import queue as queue_module
from agent_eval.services.engine.queue import finalize_task, request_task_start
from agent_eval.services.engine.runtime_config import TaskRuntimeConfig
from agent_eval.services.engine.scheduler import scheduler
from agent_eval.services.llm.client import LLMError
from agent_eval.services.storage.trace_store import trace_store as trace_store
from agent_eval.services.telemetry.runner import TelemetryCollectResult
from agent_eval.services.telemetry.scheduler import _commit_result

pytestmark = pytest.mark.asyncio

DEV_CODE = "ask-bill-dev"
QA_CODE = "ask-bill-qa"


# ---------------------------------------------------------------------- #
# D1-01：时区换算必须用真实瞬时比较，结果严格晚于 base
# ---------------------------------------------------------------------- #
def _truth_next_run(base_local: datetime, tz_name: str, at: str) -> datetime:
    """独立实现：在目标时区墙钟下找严格晚于 base 的下一次触发，再换回服务器本地。"""
    tz = ZoneInfo(tz_name)
    server_tz = base_local.astimezone().tzinfo
    current = base_local.replace(tzinfo=server_tz).astimezone(tz)
    hh, mm = (int(item) for item in at.split(":"))
    candidate = current.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if candidate <= current:
        candidate += timedelta(days=1)
    return candidate.astimezone(server_tz).replace(tzinfo=None)


@pytest.mark.parametrize("tz_name", ["Asia/Tokyo", "UTC", "America/New_York"])
def test_d1_01_next_run_in_target_timezone_is_strictly_after_base(tz_name: str) -> None:
    base_local = datetime(2026, 12, 15, 3, 0, 0)  # 服务器本地墙钟
    truth = _truth_next_run(base_local, tz_name, "20:00")
    value = compute_next_run(
        schedule_type="DAILY", schedule_time="20:00", base=base_local, timezone=tz_name
    )
    assert value.tzinfo is None
    assert value > base_local, "next_run_at 不得落到过去"
    assert value == truth


def test_d1_01_next_run_right_after_trigger_rolls_to_next_day() -> None:
    """计划刚触发 5 秒后再次计算：结果必须是明天的触发时刻，而非已经过去的今天。"""
    server_offset = datetime.now().astimezone().utcoffset()
    base_local = datetime(2026, 12, 15, 7, 0, 5)
    # 目标时区墙钟 08:00 恰好对应服务器 07:00（Asia/Shanghai → Asia/Tokyo）
    if server_offset != timedelta(hours=8):
        pytest.skip("仅在与部署一致的 UTC+8 宿主上验证该边界")
    value = compute_next_run(
        schedule_type="DAILY", schedule_time="08:00", base=base_local, timezone="Asia/Tokyo"
    )
    assert value == datetime(2026, 12, 16, 7, 0, 0)


# ---------------------------------------------------------------------- #
# D1-02：生产模式 cron 自愈不得内联执行整轮
# ---------------------------------------------------------------------- #
async def _complete_root(rounds: int, name: str) -> int:
    async with SessionLocal() as db:
        root = BatchTask(
            code=f"{name}-{uuid.uuid4().hex[:6]}",
            name=name,
            status=TaskStatus.COMPLETED,
            control_state="FINISHED",
            case_ids=[1],
            total_cases=1,
            schedule_type="IMMEDIATE",
            schedule_active=True,
            repeat_rounds=rounds,
            round_index=1,
            finished_at=datetime.now() - timedelta(minutes=5),
        )
        db.add(root)
        await db.commit()
        return int(root.id)


async def _drop_chain(root_id: int) -> None:
    async with SessionLocal() as db:
        await db.execute(
            delete(BatchTask).where(
                (BatchTask.round_prev_id == root_id) | (BatchTask.id == root_id)
            )
        )
        await db.commit()


async def test_d1_02_resume_round_chains_enqueues_instead_of_inline_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Worker 模式下「轮次链中断补链」必须交给 Worker 池，禁止在 cron 进程内联跑整轮。"""
    monkeypatch.setattr(settings, "inline_worker_enabled", False)
    inline_runs: list[int] = []
    enqueued: list[int] = []

    async def fake_start(task_id: int, **_: object) -> bool:
        inline_runs.append(task_id)
        return True

    async def fake_enqueue(task_id: int, **_: object) -> bool:
        enqueued.append(task_id)
        return True

    monkeypatch.setattr(scheduler, "start", fake_start)
    monkeypatch.setattr(queue_module, "request_task_start", fake_enqueue)
    root_id = await _complete_root(2, "D1-02 补链")
    try:
        await scheduler.resume_round_chains()
        async with SessionLocal() as db:
            children = (
                (await db.execute(select(BatchTask).where(BatchTask.round_prev_id == root_id)))
                .scalars()
                .all()
            )
        assert len(children) == 1
        assert inline_runs == [], "cron 进程不得内联执行下一轮"
        assert children[0].id in enqueued, "下一轮必须经 request_task_start 交给 Worker"
    finally:
        await _drop_chain(root_id)


# ---------------------------------------------------------------------- #
# D1-03 / D1-04：队列收口与重入
# ---------------------------------------------------------------------- #
class _TaskFixture:
    def __init__(self) -> None:
        self.project_id: int | None = None
        self.case_id: int | None = None
        self.task_id: int | None = None
        self.execution_ids: list[int] = []
        self.retry_ids: list[int] = []

    async def setup(self, **task_kwargs: Any) -> None:
        stamp = uuid.uuid4().hex[:8]
        async with open_bypass_session() as db:
            from agent_eval.models.workspace import Project

            project = (
                await db.execute(select(Project).where(Project.code == "ask-cause-dev"))
            ).scalar_one()
            self.project_id = int(project.id)
            case = TestCase(
                project_id=self.project_id,
                code=f"R3W1-{stamp}",
                name="R3 Wave1 用例",
                case_type="SINGLE",
                status="ACTIVE",
                current_version=1,
            )
            db.add(case)
            await db.flush()
            self.case_id = int(case.id)
            kwargs: dict[str, Any] = {
                "project_id": self.project_id,
                "code": f"R3W1-T-{stamp}",
                "name": "R3 Wave1 任务",
                "status": "RUNNING",
                "control_state": "RUNNING",
                "case_ids": [self.case_id],
                "total_cases": 1,
                "concurrency": 5,
                "retry_on_error": True,
                "max_error_retries": 1,
            }
            kwargs.update(task_kwargs)
            task = BatchTask(**kwargs)
            db.add(task)
            await db.flush()
            self.task_id = int(task.id)
            await db.commit()

    async def add_execution(self, *, status: str, attempt_no: int = 1) -> int:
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
                attempt_no=attempt_no,
                started_at=now(),
                finished_at=now() if status not in {"QUEUED", "RUNNING", "PENDING"} else None,
            )
            db.add(record)
            await db.commit()
            self.execution_ids.append(int(record.id))
            return int(record.id)

    async def add_retry_request(self, *, status: str = "QUEUED") -> int:
        async with open_bypass_session() as db:
            row = CaseRetryRequest(
                project_id=self.project_id,
                task_id=self.task_id,
                case_id=self.case_id,
                status=status,
            )
            db.add(row)
            await db.commit()
            self.retry_ids.append(int(row.id))
            return int(row.id)

    async def task(self) -> BatchTask:
        async with open_bypass_session() as db:
            task = await db.get(BatchTask, self.task_id)
            assert task is not None
            await db.refresh(task)
            return task

    async def execution_statuses(self) -> list[str]:
        async with open_bypass_session() as db:
            rows = (
                await db.execute(
                    select(ExecutionRecord.status)
                    .where(ExecutionRecord.id.in_(self.execution_ids))
                    .order_by(ExecutionRecord.id)
                )
            ).scalars().all()
        return [str(item) for item in rows]

    async def teardown(self) -> None:
        async with open_bypass_session() as db:
            if self.task_id is not None:
                await db.execute(
                    delete(ExecutionRecord).where(ExecutionRecord.task_id == self.task_id)
                )
                await db.execute(
                    delete(CaseRetryRequest).where(CaseRetryRequest.task_id == self.task_id)
                )
                await db.execute(delete(BatchTask).where(BatchTask.id == self.task_id))
            if self.case_id is not None:
                await db.execute(delete(TestCase).where(TestCase.id == self.case_id))
            await db.commit()


async def test_d1_03_finalize_keeps_task_running_while_retry_request_queued() -> None:
    """仍有 QUEUED 单用例重试请求时不得收口 COMPLETED，否则请求永远不会被提升。"""
    fx = _TaskFixture()
    try:
        await fx.setup()
        await fx.add_execution(status="PASSED")
        await fx.add_retry_request(status="QUEUED")
        assert await finalize_task(fx.task_id) is None
        task = await fx.task()
        assert task.status == TaskStatus.RUNNING.value
        assert task.finished_at is None
    finally:
        await fx.teardown()


async def test_d1_03_finalize_reopens_completed_task_with_stale_queued_retry() -> None:
    """兜底：任务已被收口但仍有排队重试请求 → 收敛回 RUNNING（与 FINAL-17 同口径）。"""
    fx = _TaskFixture()
    try:
        await fx.setup()
        await fx.add_execution(status="PASSED")
        await fx.add_retry_request(status="QUEUED")
        async with open_bypass_session() as db:
            task = await db.get(BatchTask, fx.task_id)
            task.status = "COMPLETED"
            task.control_state = "FINISHED"
            task.finished_at = now()
            await db.commit()
        assert await finalize_task(fx.task_id) == TaskStatus.RUNNING.value
        assert (await fx.task()).status == TaskStatus.RUNNING.value
    finally:
        await fx.teardown()


async def test_d1_04_request_task_start_rejects_running_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """普通启动语义不得对已 RUNNING 的任务重入：否则在途 QUEUED 行被终止且不重排。"""
    monkeypatch.setattr(settings, "inline_worker_enabled", False)
    fx = _TaskFixture()
    try:
        await fx.setup()
        await fx.add_execution(status="QUEUED")
        await fx.add_execution(status="RUNNING")
        assert await request_task_start(fx.task_id) is False
        assert await fx.execution_statuses() == ["QUEUED", "RUNNING"]
    finally:
        await fx.teardown()


async def test_d1_04_finalize_does_not_restart_already_running_next_round(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """子轮已 RUNNING 时，finalize 不得再次 request_task_start(next_id)。"""
    fx = _TaskFixture()
    try:
        await fx.setup(repeat_rounds=3)
        await fx.add_execution(status="PASSED")
        started: list[int] = []

        async def _existing_child(task_id: int, **_: object) -> int:
            return 424242

        async def _spy_start(task_id: int, **_: object) -> bool:
            started.append(task_id)
            return True

        async def _running(run_id: int) -> str:
            return TaskStatus.RUNNING.value

        monkeypatch.setattr(scheduler, "_ensure_next_round", _existing_child)
        monkeypatch.setattr(scheduler, "_round_status", _running)
        monkeypatch.setattr(queue_module, "request_task_start", _spy_start)
        assert await finalize_task(fx.task_id) == TaskStatus.COMPLETED.value
        assert started == [], "已 RUNNING 的子轮不得被重新入队"
    finally:
        await fx.teardown()


# ---------------------------------------------------------------------- #
# D1-05：并发上限口径统一
# ---------------------------------------------------------------------- #
def test_d1_05_runtime_concurrency_matches_schema_upper_bound() -> None:
    values = (50, 5.0, True, 1, False, 0, 0.0, False)
    assert TaskRuntimeConfig.from_values(*values).concurrency == 50
    assert TaskRuntimeConfig.from_values(200, *values[1:]).concurrency == 200
    assert TaskRuntimeConfig.from_values(999, *values[1:]).concurrency == 200


# ---------------------------------------------------------------------- #
# D2-01：审批合流刷新模板引用计数 + 删除保护实时计数
# ---------------------------------------------------------------------- #
async def _create_template(project_id: int, code: str) -> int:
    async with open_bypass_session() as db:
        template = PromptTemplate(
            project_id=project_id,
            domain_id=None,
            code=code,
            name=f"模板 {code}",
            template_type="LLM_JUDGE",
            is_active=True,
            ref_count=0,
        )
        db.add(template)
        await db.commit()
        return int(template.id)


async def _drop_templates(*template_ids: int) -> None:
    async with open_bypass_session() as db:
        await db.execute(
            delete(PromptTemplate).where(PromptTemplate.id.in_(list(template_ids)))
        )
        await db.commit()


async def test_d2_01_promotion_refreshes_target_template_ref_count(
    projects: dict[str, int],  # noqa: F811
    operator: CurrentUser,  # noqa: F811
    reviewer: CurrentUser,  # noqa: F811
    cleanup,  # noqa: F811
) -> None:
    from test_case_flow_promotion import _add_execution, _create_case

    from agent_eval.services.case_flow import service

    case_ids, promotion_ids = cleanup
    dev_id, qa_id = projects[DEV_CODE], projects[QA_CODE]
    stamp = uuid.uuid4().hex[:8]
    code = f"R3-TPL-{stamp}"
    dev_tpl = await _create_template(dev_id, code)
    qa_tpl = await _create_template(qa_id, code)
    try:
        dev_case_id, _ = await _create_case(dev_id, code=f"P4-DEV-{stamp}", name="引用模板的用例")
        case_ids.add(dev_case_id)
        async with open_bypass_session() as db:
            case = await db.get(TestCase, dev_case_id)
            case.judge_template_id = dev_tpl
            case.judge_template_strategy = "LATEST"
            from agent_eval.services.revision.snapshot import build_snapshot

            revision = (
                await db.execute(
                    select(TestCaseRevisionModel).where(
                        TestCaseRevisionModel.case_id == dev_case_id,
                        TestCaseRevisionModel.version == 1,
                    )
                )
            ).scalar_one()
            revision.snapshot = build_snapshot(case)
            await db.commit()
        await _add_execution(dev_id, dev_case_id, status="PASS")
        passed = await service.submit_promotion(dev_id, [dev_case_id], operator=operator, note="模板引用")
        assert len(passed) == 1 and passed[0].status == "PENDING", passed[0].gate_report
        promotion_ids.add(passed[0].id)
        approved = await service.approve_promotion(
            passed[0].id, project_id=qa_id, reviewer=reviewer, comment="合入"
        )
        case_ids.add(approved.target_case_id)
        async with open_bypass_session() as db:
            target = await db.get(TestCase, approved.target_case_id)
            assert target.judge_template_id == qa_tpl
            template = await db.get(PromptTemplate, qa_tpl)
            await db.refresh(template)
            assert template.ref_count == 1, "合流创建的用例引用必须计入目标模板 ref_count"
    finally:
        await _drop_templates(dev_tpl, qa_tpl)


async def test_d2_01_delete_template_blocked_by_realtime_reference_count() -> None:
    """ref_count 列漂移为 0 时，删除保护仍须按实时引用计数拒绝（与 /usage 口径一致）。"""
    project_id = await _project_id(DEV_CODE)
    stamp = uuid.uuid4().hex[:8]
    tpl_id = await _create_template(project_id, f"R3-DEL-{stamp}")
    case_id: int | None = None
    transport = httpx.ASGITransport(app=app)
    try:
        async with open_bypass_session() as db:
            case = TestCase(
                project_id=project_id,
                code=f"R3-DEL-CASE-{stamp}",
                name="引用待删模板的用例",
                case_type="SINGLE",
                status="ACTIVE",
                current_version=1,
                judge_template_id=tpl_id,
                judge_template_strategy="LATEST",
            )
            db.add(case)
            await db.commit()
            case_id = int(case.id)
        async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as client:
            resp = await client.post(
                "/auth/login",
                json={"username": settings.admin_username, "password": settings.admin_password},
            )
            assert resp.status_code == 200, resp.text
            headers = {
                "Authorization": f"Bearer {resp.json()['access_token']}",
                "X-Project-Id": str(project_id),
            }
            resp = await client.delete(f"/prompts/{tpl_id}", headers=headers)
            assert resp.status_code == 409, resp.text
        async with open_bypass_session() as db:
            assert await db.get(PromptTemplate, tpl_id) is not None
            case = await db.get(TestCase, case_id)
            assert case is not None and case.judge_template_id == tpl_id
    finally:
        async with open_bypass_session() as db:
            if case_id is not None:
                await db.execute(delete(TestCase).where(TestCase.id == case_id))
            await db.commit()
        await _drop_templates(tpl_id)


async def _project_id(code: str) -> int:
    from agent_eval.models.workspace import Project

    async with open_bypass_session() as db:
        return int(
            (await db.execute(select(Project.id).where(Project.code == code))).scalar_one()
        )


# ---------------------------------------------------------------------- #
# D3-05：领域总览跨项目聚合不受当前项目上下文影响
# ---------------------------------------------------------------------- #
async def test_d3_05_domains_overview_aggregates_across_allowed_projects(
    rbac_world: dict,  # noqa: F811
) -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as client:
        resp = await client.post(
            "/auth/login",
            json={
                "username": rbac_world["qa_lead"],
                "password": "Str0ng-Passw0rd!",
            },
        )
        assert resp.status_code == 200, resp.text
        headers = {"Authorization": f"Bearer {resp.json()['access_token']}"}
        dev_id = await _project_id("ask-bill-dev")
        # 显式绑定 DEV 项目：总览仍必须聚合 QA / ask-plan 项目的统计
        resp = await client.get(
            "/workspaces/domains/overview", headers={**headers, "X-Project-Id": str(dev_id)}
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        by_code = {p["code"]: p for d in body["domains"] for p in d["projects"]}
        assert {"ask-bill-dev", "ask-bill-qa", "ask-plan-dev", "ask-plan-qa"} <= set(by_code)
        non_bound = [by_code[c]["case_count"] for c in ("ask-bill-qa", "ask-plan-dev", "ask-plan-qa")]
        assert any(count > 0 for count in non_bound), (
            "非当前绑定项目的用例统计被租户守卫塌缩为 0"
        )


# ---------------------------------------------------------------------- #
# D4-04：契约模式不得吞掉不可重试的 LLMError
# ---------------------------------------------------------------------- #
class _NonRetryableClient:
    def __init__(self, *args: object, **kwargs: object) -> None:
        pass

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        return None

    async def chat(self, *args: object, **kwargs: object) -> None:
        raise LLMError("HTTP 401 Unauthorized", retryable=False)


async def test_d4_04_chat_json_reraises_non_retryable_llm_error(monkeypatch: pytest.MonkeyPatch) -> None:
    import agent_eval.services.grading.semantic as semantic_module
    from agent_eval.services.llm.client import ModelContext

    monkeypatch.setattr(semantic_module, "LLMClient", _NonRetryableClient)
    model = ModelContext(
        id=1,
        code="JUDGE",
        name="judge",
        role="JUDGE",
        base_url="http://127.0.0.1:1/v1",
        api_key=None,
        model_name="mock",
        temperature=0.0,
        top_p=None,
        max_tokens=10,
        timeout_seconds=1.0,
        rpm_limit=0,
        max_retries=0,
        response_format_json=True,
    )
    with pytest.raises(LLMError) as exc_info:
        await semantic_module._chat_json(model, "system", "user")
    assert exc_info.value.retryable is False


async def test_d4_04_grade_answer_propagates_non_retryable_llm_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_grading_answer_grader import _TEXT_ONLY_SNAPSHOT

    import agent_eval.services.grading.claims as claims_module
    import agent_eval.services.grading.semantic as semantic_module
    from agent_eval.services.grading.answer_grader import grade_answer
    from agent_eval.services.llm.client import ModelContext

    monkeypatch.setattr(semantic_module, "LLMClient", _NonRetryableClient)
    monkeypatch.setattr(claims_module, "LLMClient", _NonRetryableClient)
    judge = ModelContext(
        id=1,
        code="JUDGE",
        name="judge",
        role="JUDGE",
        base_url="http://127.0.0.1:1/v1",
        api_key=None,
        model_name="mock",
        temperature=0.0,
        top_p=None,
        max_tokens=10,
        timeout_seconds=1.0,
        rpm_limit=0,
        max_retries=0,
        response_format_json=True,
    )
    records = [{"query": "服务态度如何？", "final_answer": "我们非常重视您的体验。"}]
    with pytest.raises(LLMError) as exc_info:
        await grade_answer(snapshot=_TEXT_ONLY_SNAPSHOT, turn_records=records, judge_model=judge)
    assert exc_info.value.retryable is False


# ---------------------------------------------------------------------- #
# D5-01：approval.withdrawn 投递阶段按同一作用域 / 权限复核
# ---------------------------------------------------------------------- #
async def test_d5_01_withdrawn_ws_delivery_survives_dispatch_recheck(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_rbac_and_onboarding import _make_user

    from agent_eval.models.user import sys_user_role
    from agent_eval.models.workspace import AgentDomain, DomainMember

    async with open_bypass_session() as db:
        domain = (
            await db.execute(select(AgentDomain).where(AgentDomain.code == "ask-bill"))
        ).scalar_one()
        owner = await _make_user(
            db,
            f"r3_owner_{uuid.uuid4().hex[:8]}",
            domain_memberships=(("ask-bill", "DOMAIN_OWNER"),),
        )
        admin_id = await db.scalar(
            select(SysUser.id).where(SysUser.username == settings.admin_username)
        )
        row = ApprovalRequest(
            kind="JOIN_DOMAIN",
            category="ACCESS",
            status="PENDING",
            target_scope="DOMAIN",
            target_domain_id=int(domain.id),
            resource_type="domain_member",
            requested_by_id=int(admin_id),
            requested_by_name=settings.admin_username,
            title="D5-01 撤回投递复核",
            dedupe_key=f"D5-01:{uuid.uuid4().hex[:8]}",
        )
        db.add(row)
        await db.commit()
        approval_id, owner_id, _domain_id = int(row.id), int(owner.id), int(domain.id)
    event_id: int | None = None
    try:
        admin = CurrentUser(
            id=admin_id,
            username=settings.admin_username,
            display_name="管理员",
            roles=frozenset({"SYSTEM_ADMIN"}),
            permissions=frozenset(ALL_PERMISSION_CODES),
            is_admin=True,
        )
        await ApprovalService().withdraw(approval_id, user=admin)
        async with open_bypass_session() as db:
            event = (
                await db.execute(
                    select(NotificationEvent).where(
                        NotificationEvent.event_type == "approval.withdrawn",
                        NotificationEvent.resource_id == str(approval_id),
                    )
                )
            ).scalars().first()
            assert event is not None
            event_id = int(event.id)
            ws = (
                await db.execute(
                    select(NotificationDelivery).where(
                        NotificationDelivery.event_id == event_id,
                        NotificationDelivery.user_id == owner_id,
                        NotificationDelivery.delivery_kind == "WEBSOCKET",
                    )
                )
            ).scalars().all()
            assert ws, "域管理员必须获得 approval.withdrawn 的实时投递"
            assert all(item.status != "DEAD" for item in ws), [
                item.error_message for item in ws
            ]
    finally:
        async with open_bypass_session() as db:
            if event_id is not None:
                await db.execute(
                    delete(NotificationDelivery).where(
                        NotificationDelivery.event_id == event_id
                    )
                )
                await db.execute(
                    delete(NotificationEvent).where(NotificationEvent.id == event_id)
                )
            await db.execute(delete(ApprovalRequest).where(ApprovalRequest.id == approval_id))
            await db.execute(delete(DomainMember).where(DomainMember.user_id == owner_id))
            await db.execute(delete(sys_user_role).where(sys_user_role.c.user_id == owner_id))
            await db.execute(delete(SysUser).where(SysUser.id == owner_id))
            await db.commit()


# ---------------------------------------------------------------------- #
# D5-02：阶段 B 收敛删除动态密钥后，重拉不得失去脱敏集
# ---------------------------------------------------------------------- #
async def test_d5_02_convergence_flags_discarded_runtime_secrets_and_blocks_refresh() -> None:
    from agent_eval.services.telemetry.refresh_guard import telemetry_refresh_block_reason

    project_id = await _project_id(DEV_CODE)
    stamp = uuid.uuid4().hex[:8]
    async with open_bypass_session() as db:
        from agent_eval.models.workspace import Project

        case = TestCase(
            project_id=project_id,
            code=f"R3-D502-{stamp}",
            name="D5-02 用例",
            case_type="SINGLE",
            status="ACTIVE",
            current_version=1,
        )
        db.add(case)
        await db.flush()
        case_id = int(case.id)
        record = ExecutionRecord(
            project_id=project_id,
            project_stage="DEV",
            trace_uid=str(uuid.uuid4()),
            case_id=case_id,
            case_version=1,
            source="DEBUG",
            status="PASSED",
            pass_flag=True,
            attempt_no=1,
            started_at=now(),
            finished_at=now(),
            telemetry_status="PENDING",
            telemetry_attempts=0,
        )
        db.add(record)
        await db.flush()
        domain_id = (await db.get(Project, project_id)).domain_id
        ref = await trace_store.write_turn_payload(
            project_id=project_id,
            execution_id=int(record.id),
            task_id=None,
            turn_index=1,
            payload={"turns": {"1": {"final_answer": "ok"}}},
        )
        record.trace_blob_ref = ref.ref
        await db.commit()
        execution_id = int(record.id)
    try:
        await trace_store.write_execution_secrets(
            project_id=project_id, ref=ref.ref, values={"RUNTIME-TOKEN-R3"}
        )
        assert await _commit_result(
            execution_id=execution_id,
            project_id=project_id,
            stage="DEV",
            domain_id=domain_id,
            expected_reclaim_count=0,
            expected_status="PENDING",
            result=TelemetryCollectResult.complete(),
            provider_id=None,
            trace_ref=ref.ref,
        )
        # P1-05 不变量：收敛后旁路文件仍必须删除
        assert (
            await trace_store.read_execution_secrets(project_id=project_id, ref=ref.ref) == set()
        )
        reason = await telemetry_refresh_block_reason(
            project_id=project_id, trace_ref=ref.ref
        )
        assert reason is not None and "动态密钥" in reason
    finally:
        await trace_store.delete_execution_trace(project_id=project_id, ref=ref.ref)
        async with open_bypass_session() as db:
            await db.execute(delete(ExecutionRecord).where(ExecutionRecord.id == execution_id))
            await db.execute(delete(TestCase).where(TestCase.id == case_id))
            await db.commit()


async def test_d5_02_refresh_allowed_without_runtime_secrets() -> None:
    from agent_eval.services.telemetry.refresh_guard import telemetry_refresh_block_reason

    project_id = await _project_id(DEV_CODE)
    ref = await trace_store.write_turn_payload(
        project_id=project_id,
        execution_id=930_001,
        task_id=None,
        turn_index=1,
        payload={"turns": {"1": {"final_answer": "ok"}}},
    )
    try:
        assert (
            await telemetry_refresh_block_reason(project_id=project_id, trace_ref=ref.ref)
            is None
        )
    finally:
        await trace_store.delete_execution_trace(project_id=project_id, ref=ref.ref)


# ---------------------------------------------------------------------- #
# S-09：LLM 客户端必须经 safe_client_kwargs 接入 SSRF 守卫传输
# ---------------------------------------------------------------------- #
def test_s_09_llm_client_uses_guarded_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_eval.core.net_guard import GuardedAsyncTransport
    from agent_eval.services.llm import client as client_module
    from agent_eval.services.llm.client import LLMClient, ModelContext

    captured: list[dict[str, Any]] = []

    class FakeAsyncClient:
        def __init__(self, **kwargs: Any) -> None:
            captured.append(dict(kwargs))

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *exc_info: object) -> None:
            return None

        async def post(self, *args: object, **kwargs: object) -> None:
            raise httpx.ConnectError("noop")

        async def get(self, *args: object, **kwargs: object) -> None:
            raise httpx.ConnectError("noop")

    monkeypatch.setattr(client_module.httpx, "AsyncClient", FakeAsyncClient)
    model = ModelContext(
        id=1,
        code="JUDGE",
        name="judge",
        role="JUDGE",
        base_url="http://127.0.0.1:1/v1",
        api_key=None,
        model_name="mock",
        temperature=0.0,
        top_p=None,
        max_tokens=10,
        timeout_seconds=1.0,
        rpm_limit=0,
        max_retries=0,
        response_format_json=True,
    )
    llm = LLMClient(model)
    llm._http()
    assert captured and isinstance(captured[0].get("transport"), GuardedAsyncTransport)
    assert captured[0].get("trust_env") is False
    assert captured[0].get("follow_redirects") is False


async def test_s_09_opencode_clients_use_guarded_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_eval.core.net_guard import GuardedAsyncTransport
    from agent_eval.services.llm import client as client_module
    from agent_eval.services.llm.client import LLMClient, ModelContext

    captured: list[dict[str, Any]] = []

    class FakeAsyncClient:
        def __init__(self, **kwargs: Any) -> None:
            captured.append(dict(kwargs))

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *exc_info: object) -> None:
            return None

        async def post(self, *args: object, **kwargs: object) -> None:
            raise httpx.ConnectError("noop")

        async def get(self, *args: object, **kwargs: object) -> None:
            raise httpx.ConnectError("noop")

    monkeypatch.setattr(client_module.httpx, "AsyncClient", FakeAsyncClient)
    model = ModelContext(
        id=1,
        code="OC",
        name="opencode",
        role="JUDGE",
        base_url="http://127.0.0.1:1",
        api_key=None,
        model_name="mock",
        temperature=0.0,
        top_p=None,
        max_tokens=10,
        timeout_seconds=1.0,
        rpm_limit=0,
        max_retries=0,
        response_format_json=True,
        connection_type="OPENCODE",
        serve_url="http://127.0.0.1:1",
    )
    llm = LLMClient(model)
    with pytest.raises(LLMError):
        await llm._opencode_health()
    with pytest.raises((LLMError, httpx.HTTPError)):
        await llm._opencode_once("ping", False, 0.0)
    assert captured, "OpenCode 路径必须构造 httpx 客户端"
    for kwargs in captured:
        assert isinstance(kwargs.get("transport"), GuardedAsyncTransport)
        assert kwargs.get("trust_env") is False
        assert kwargs.get("follow_redirects") is False
