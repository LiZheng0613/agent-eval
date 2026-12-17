"""端到端状态机、适配/判分/LLM 与安全/RBAC/IO 重构回归测试。"""

from __future__ import annotations

import asyncio
import time
import types
import uuid
from io import BytesIO
from typing import Any

import httpx
import pytest
from openpyxl import load_workbook
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import Column, MetaData, String, Table, delete, select
from sqlalchemy.dialects import postgresql

from agent_eval.core.config import settings
from agent_eval.core.control_store import ControlStore, control_store
from agent_eval.core.event_bus import EventBus
from agent_eval.core.exceptions import ValidationError as AppValidationError
from agent_eval.core.rate_limiter import QpsLimiter
from agent_eval.core.search import keyword_condition
from agent_eval.db.session import SessionLocal
from agent_eval.main import app
from agent_eval.mcp.formatter import mask_payload
from agent_eval.mcp.tools.admin import manage_maintenance
from agent_eval.mcp.tools.dashboard import environment_comparison
from agent_eval.models.enums import TaskRole, TaskScheduleType, TaskStatus, TemplateType
from agent_eval.models.user import SysRole, SysUser
from agent_eval.schemas.case import CaseUpdate, FactAtom, ResponseContract
from agent_eval.schemas.environment import EnvironmentUpdate
from agent_eval.schemas.model_config import ModelConfigUpdate
from agent_eval.schemas.task import TaskScheduleUpdate
from agent_eval.services.adapter.sse import SseResult, _merge_frame
from agent_eval.services.auth.service import create_user
from agent_eval.services.capability.executors.base import CapabilityExecutorError
from agent_eval.services.capability.executors.cypher_tool import ensure_read_only
from agent_eval.services.capability.factory import build_executor
from agent_eval.services.engine import metrics as metrics_mod
from agent_eval.services.engine.context import resolve_template
from agent_eval.services.engine.metrics import (
    LatestExecutionSummary,
    build_distribution,
    compute_task_metrics,
)
from agent_eval.services.engine.scheduler import BatchScheduler
from agent_eval.services.engine.state_machine import (
    is_chain_root_task,
    is_plan_task,
    is_run_task,
    resolve_case_retry_outcome,
    task_role_of,
)
from agent_eval.services.engine.task_state import available_actions
from agent_eval.services.grading.answer_grader import grade_answer
from agent_eval.services.grading.behavior import detect_behavior
from agent_eval.services.grading.matchers import match_banned, match_fact
from agent_eval.services.io.excel import export_cases_xlsx, parse_excel
from agent_eval.services.io.execution_excel import cell_text, truncate_excerpt
from agent_eval.services.llm.json_parser import parse_json_object
from agent_eval.services.templating.engine import render_text


# ---------------------------------------------------------------------- #
# Phase 1: 状态机、指标、事件总线与控制面
# ---------------------------------------------------------------------- #
def test_state_machine_resolve_case_retry_outcome() -> None:
    """ABORTED/FAILED 任务只重跑 1 条用例时，仍有未完成用例不得伪装为 COMPLETED。"""
    status_partial, ctrl_partial = resolve_case_retry_outcome(
        previous_status=TaskStatus.ABORTED.value,
        unfinished_cases=3,
        aborted=False,
    )
    assert status_partial == TaskStatus.ABORTED
    assert ctrl_partial == "ABORTED"

    status_failed, ctrl_failed = resolve_case_retry_outcome(
        previous_status=TaskStatus.FAILED.value,
        unfinished_cases=2,
        aborted=False,
    )
    assert status_failed == TaskStatus.FAILED
    assert ctrl_failed == "FAILED"

    status_done, ctrl_done = resolve_case_retry_outcome(
        previous_status=TaskStatus.ABORTED.value,
        unfinished_cases=0,
        aborted=False,
    )
    assert status_done == TaskStatus.COMPLETED
    assert ctrl_done == "FINISHED"


def test_state_machine_task_role_chain_root_and_available_actions() -> None:
    """统一 PLAN/RUN 角色判定、链根判定（排除 DAILY/WEEKLY）与动作集合。"""
    daily_multi = types.SimpleNamespace(
        task_role=TaskRole.PLAN,
        schedule_type=TaskScheduleType.DAILY,
        schedule_source_id=None,
        repeat_rounds=3,
        status=TaskStatus.SCHEDULED,
        schedule_active=True,
        control_state="SCHEDULED",
        unfinished_cases=0,
    )
    assert task_role_of(daily_multi) == TaskRole.PLAN
    assert is_plan_task(daily_multi) is True
    assert is_run_task(daily_multi) is False
    # 周期计划每次触发自成一链，计划本体不应被当作单条轮次链根
    assert is_chain_root_task(daily_multi) is False

    one_shot_scheduled_plan = types.SimpleNamespace(
        task_role=TaskRole.PLAN,
        schedule_type=TaskScheduleType.SCHEDULED,
        schedule_source_id=None,
        repeat_rounds=1,
        status=TaskStatus.COMPLETED,
        schedule_active=False,
        control_state="FINISHED",
        unfinished_cases=0,
    )
    assert is_plan_task(one_shot_scheduled_plan) is True
    assert is_chain_root_task(one_shot_scheduled_plan) is False
    # 1 轮 SCHEDULED 计划触发后，派生批次仍在执行时应允许 stop_plan
    assert "stop_plan" in available_actions(
        one_shot_scheduled_plan, active_run_status=TaskStatus.RUNNING
    )
    assert "stop_plan" not in available_actions(
        one_shot_scheduled_plan, active_run_status=None
    )

    immediate_chain_root = types.SimpleNamespace(
        task_role=TaskRole.RUN,
        schedule_type=TaskScheduleType.IMMEDIATE,
        schedule_source_id=None,
        repeat_rounds=3,
        status=TaskStatus.COMPLETED,
        schedule_active=True,
        control_state="FINISHED",
        unfinished_cases=0,
    )
    assert is_run_task(immediate_chain_root) is True
    assert is_chain_root_task(immediate_chain_root) is True
    # 整链已收口时不再暴露 stop_plan；链仍在执行时暴露 stop_plan
    assert "stop_plan" not in available_actions(
        immediate_chain_root, chain_status=TaskStatus.COMPLETED
    )
    assert "stop_plan" in available_actions(
        immediate_chain_root, chain_status=TaskStatus.RUNNING
    )


def test_metrics_build_distribution_preserves_pending_records() -> None:
    """build_distribution 不应覆盖已有 PENDING 记录数，而应累加未开始用例数。"""
    records = [
        LatestExecutionSummary(1, "PASS", 100.0, 20.0, 1, 90.0, 10, 20, 1),
        LatestExecutionSummary(2, "PENDING", None, None, 1, None, 0, 0, 1),
    ]
    dist = build_distribution(records, total_cases=4)
    assert dist.PASS == 1
    assert dist.PENDING == 3


def test_qps_limiter_set_qps_clamps_next_at() -> None:
    """调高 QPS 时必须收敛 _next_at，不能残留旧低速率的长等待窗口。"""
    limiter = QpsLimiter(0.1)  # 10 秒间隔
    now = time.monotonic()
    limiter._next_at = now + 10.0
    limiter.set_qps(10.0)  # 0.1 秒间隔
    assert limiter._next_at <= time.monotonic() + 0.25


@pytest.mark.asyncio
async def test_control_store_transition_and_fail_closed() -> None:
    """transition 在本地模式正常校验 CAS，在 Redis 异常时严格 fail-closed。"""
    store = ControlStore()
    await store.set_state(999, "RUNNING")
    assert await store.transition(999, "ABORTING", expected={"RUNNING"}) is True
    assert await store.get_state(999) == "ABORTING"
    assert await store.transition(999, "FINISHED", expected={"RUNNING"}) is False

    class _BrokenRedis:
        async def eval(self, *_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("redis down")

    store._redis = _BrokenRedis()
    store._connected = True
    assert await store.transition(999, "ABORTED", expected={"ABORTING"}) is False
    assert store.using_redis is False


@pytest.mark.asyncio
async def test_scheduler_plan_batch_active_and_step_down_local(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """单轮 SCHEDULED 计划正常触发后 _plan_batch_active 为 True；_step_down_local 不写全局中止态。"""
    sched = BatchScheduler()

    class _FakeDb:
        def __init__(self, parent: Any) -> None:
            self._parent = parent

        async def get(self, _model: Any, _id: int) -> Any:
            return self._parent

    class _SessionCtx:
        def __init__(self, parent: Any) -> None:
            self._db = _FakeDb(parent)

        async def __aenter__(self) -> _FakeDb:
            return self._db

        async def __aexit__(self, *_exc: object) -> bool:
            return False

    normal_one_shot_plan = types.SimpleNamespace(
        id=10,
        schedule_type=TaskScheduleType.SCHEDULED,
        repeat_rounds=1,
        status=TaskStatus.COMPLETED,
        schedule_active=False,
        control_state="FINISHED",
    )
    stopped_one_shot_plan = types.SimpleNamespace(
        id=11,
        schedule_type=TaskScheduleType.SCHEDULED,
        repeat_rounds=1,
        status=TaskStatus.ABORTED,
        schedule_active=False,
        control_state="ABORTED",
    )
    monkeypatch.setattr(
        "agent_eval.services.engine.scheduler.SessionLocal",
        lambda: _SessionCtx(normal_one_shot_plan),
    )
    assert await sched._plan_batch_active(types.SimpleNamespace(schedule_source_id=10)) is True

    monkeypatch.setattr(
        "agent_eval.services.engine.scheduler.SessionLocal",
        lambda: _SessionCtx(stopped_one_shot_plan),
    )
    assert await sched._plan_batch_active(types.SimpleNamespace(schedule_source_id=11)) is False

    # _step_down_local 只取消本机 worker，不改写 control_store
    await control_store.set_state(42, "RUNNING")
    dummy_worker = asyncio.create_task(asyncio.sleep(60))
    sched._workers[42] = dummy_worker
    sched._run_tokens[42] = "tok-old"
    await sched._step_down_local(42, "tok-old")
    await asyncio.sleep(0)
    assert dummy_worker.cancelled() is True
    assert await control_store.get_state(42) == "RUNNING"


def test_excel_strips_illegal_xml_control_chars_and_truncate_excerpt_none() -> None:
    """Excel 导出剥离 XML 非法控制字符，且 truncate_excerpt(None) 安全返回空串。"""
    assert cell_text("ok\x00\x1btext") == "oktext"
    assert truncate_excerpt(None) == ""
    raw = export_cases_xlsx(
        [
            {
                "code": "C-CTRL",
                "name": "bad\x00name\x07",
                "case_type": "SINGLE",
                "query": "hello\x0bworld",
            }
        ]
    )
    wb = load_workbook(BytesIO(raw))
    sheet = wb.active
    assert sheet.cell(row=2, column=2).value == "badname"


@pytest.mark.asyncio
async def test_mcp_dashboard_admin_and_mask_fixes() -> None:
    """验证 MCP compare_environments 字段键、run_cleanup dry_run 解析与密钥脱敏。"""

    class _StubClient:
        async def request_json(
            self, method: str, path: str, **kwargs: Any
        ) -> Any:
            if path == "/executions/environment-summary":
                return {"environments": [{"code": "env-a", "pass_rate": 98.0}]}
            if path == "/maintenance/cleanup/run":
                return {"dry_run": True, "deleted_total": 0}
            return {}

    client = _StubClient()
    env_res = await environment_comparison(client, days=7)  # type: ignore[arg-type]
    assert len(env_res.data["environments"]) == 1
    assert "1 个执行环境" in env_res.summary

    cleanup_res = await manage_maintenance(
        client, action="run_cleanup", payload={}  # type: ignore[arg-type]
    )
    # R2 FINAL-31：清理改为 202 异步受理，MCP 不再同步死等并宣称「完成」；
    # 摘要必须是「已受理」，并附带 run 状态（PENDING）与查询指引。
    assert "预演已受理" in cleanup_res.summary
    assert cleanup_res.data["cleanup"]["status"] == "PENDING"
    assert cleanup_res.data["cleanup"]["dry_run"] is True
    assert cleanup_res.data["cleanup"]["deleted_total"] == 0
    assert any("list_runs" in hint for hint in cleanup_res.hints)

    masked = mask_payload(
        {
            "name": "ds1",
            "auth_config": {"api_key": "sk-secret", "token": "tok-123"},
            "password": "pwd",
        }
    )
    assert masked["name"] == "ds1"
    assert masked["password"] == "******"
    assert masked["auth_config"]["api_key"] == "******"
    assert masked["auth_config"]["token"] == "******"


@pytest.mark.asyncio
async def test_metrics_aborted_excluded_from_finished_and_pass_rate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ABORTED 不计入 finished_cases 与通过率分母，确保 finished + unfinished == total。"""

    async def fake_latest(_db: Any, _task_id: int) -> list[LatestExecutionSummary]:
        return [
            LatestExecutionSummary(1, "PASS", 100.0, 20.0, 1, 90.0, 10, 20, 1),
            LatestExecutionSummary(2, "FAIL", 200.0, 40.0, 2, 50.0, 10, 20, 1),
            LatestExecutionSummary(3, "ABORTED", 50.0, 10.0, 1, None, 5, 0, 1),
        ]

    monkeypatch.setattr(metrics_mod, "latest_executions", fake_latest)
    task = types.SimpleNamespace(
        id=1,
        status=TaskStatus.ABORTED.value,
        control_state="ABORTED",
        total_cases=4,
        case_ids=[1, 2, 3, 4],
        started_at=None,
        finished_at=None,
    )
    result = await compute_task_metrics(None, task)  # type: ignore[arg-type]
    assert result.finished_cases == 2
    assert result.status_distribution.ABORTED == 1
    assert result.status_distribution.PENDING == 1
    assert result.pass_rate == 50.0
    assert result.elapsed_seconds == 0.0


@pytest.mark.asyncio
async def test_event_bus_drop_oldest_preserves_terminal_status() -> None:
    """队列写满时淘汰最旧事件，确保最新终态 status 事件不被丢弃。"""
    bus = EventBus()
    queue = await bus.subscribe(101)
    try:
        for seq in range(205):
            await bus.publish(101, {"type": "progress", "seq": seq})
        await bus.publish(101, {"type": "status", "status": "COMPLETED"})
        events = []
        while not queue.empty():
            events.append(queue.get_nowait())
    finally:
        await bus.unsubscribe(101, queue)
    assert len(events) == 200
    assert events[-1] == {"type": "status", "status": "COMPLETED"}


@pytest.mark.asyncio
async def test_control_store_jti_revocation_and_lock_state() -> None:
    """本地降级模式下 Token 吊销表与锁状态查询正确工作。"""
    store = ControlStore()
    assert await store.is_jti_revoked("jti-1") is False
    await store.revoke_jti("jti-1", 60)
    assert await store.is_jti_revoked("jti-1") is True

    lock_name = "test:lock:1"
    assert await store.is_locked(lock_name) is False
    assert await store.acquire_lock(lock_name, "tok-a", 30) is True
    assert await store.is_locked(lock_name) is True
    await store.release_lock(lock_name, "tok-a")
    assert await store.is_locked(lock_name) is False


# ---------------------------------------------------------------------- #
# Phase 2: 适配层、判分引擎与 LLM 解析
# ---------------------------------------------------------------------- #
def test_sse_deep_merge_does_not_mutate_history_frames() -> None:
    """SSE 元数据深拷贝合并不得篡改历史帧内的嵌套对象。"""
    result = SseResult()
    frame1 = {"meta": {"step": 1, "tags": ["a"]}}
    frame2 = {"meta": {"step": 2, "tags": ["b"]}}
    _merge_frame(result, frame1)
    _merge_frame(result, frame2)
    assert result.frames[0]["meta"]["step"] == 1
    assert result.frames[0]["meta"]["tags"] == ["a"]
    assert result.merged_metadata["meta"]["step"] == 2


def test_behavior_contract_enforces_allowed_and_ignores_polite_closing() -> None:
    """响应契约：allowed 列表必须生效，礼貌结束语不得误判为澄清反问，0 命中假设不入选。"""
    contract = ResponseContract.model_validate(
        {
            "allowed": ["clarify", "partial"],
            "clarify": {"must_ask_slot": ["账期"]},
            "partial": {"must_cover_fact_ids": ["f1"]},
        }
    )
    res_refuse = detect_behavior(contract, "抱歉，我无法回答此问题，暂无权限查询。")
    assert res_refuse.allowed is False

    # 礼貌结束语不应被判定为澄清反问
    res_polite = detect_behavior(
        contract, "您的本月话费为 100 元。请问还有其他需要帮您的吗？"
    )
    assert res_polite.detected != "clarify"

    # 假设分支若 0 个事实命中，不应强行匹配第一个 scenario
    assumption_contract = ResponseContract.model_validate(
        {
            "allowed": ["clarify", "answer_with_assumption"],
            "clarify": {"must_ask_slot": ["账期"]},
            "answer_with_assumption": {
                "must_state_assumption": True,
                "scenarios": [
                    {
                        "assumption": "含税口径",
                        "must": {"bill_total": "999元"},
                    },
                ],
            },
        }
    )
    res_zero = detect_behavior(assumption_contract, "假设按默认口径计算，账单金额为 100 元。")
    assert res_zero.matched_scenario is None


def test_matchers_fact_atom_list_aliases_and_date_normalization() -> None:
    """match_fact / match_banned 兼容 list[str] 别名、中文日期归一化与字符串 false。"""
    fact_with_list_aliases = FactAtom(
        id="f1",
        kind="set",
        label="产品列表",
        values=["云主机"],
        aliases=["ECS", "弹性云"],
    )
    outcome = match_fact(fact_with_list_aliases, "当前已订购 ECS 服务", [])
    assert outcome.passed is True

    banned = FactAtom(
        id="b1",
        kind="text",
        label="禁止产品",
        value="旧套餐",
        aliases=["历史套餐A"],
    )
    hit = match_banned(banned, "您使用的是历史套餐A")
    assert hit == "历史套餐A"

    date_fact = FactAtom(id="d1", kind="date", label="出账日", value="2025年3月5日")
    assert match_fact(date_fact, "出账日期为 2025-03-05", []).passed is True

    bool_fact = FactAtom(
        id="k1",
        kind="boolean",
        label="是否欠费",
        value="false",
        keywords=["已欠费"],
    )
    assert match_fact(bool_fact, "当前账户状态正常，费用结清。", []).passed is True


@pytest.mark.asyncio
async def test_answer_grader_diagnostics_and_verified_facts_strict() -> None:
    """无工具调用给出数值结论需触发 evidence_gap/lucky_pass；strict 模式合并 verified_facts 不死锁。"""
    result = await grade_answer(
        snapshot={
            "input_type": "CLEAR",
            "answer_envelope": {
                "must": [
                    {
                        "id": "amount",
                        "kind": "scalar",
                        "label": "账单金额",
                        "value": 128.5,
                        "unit": "元",
                    }
                ],
                "extras_policy": "strict",
            },
            "verified_facts": [
                {
                    "id": "vf_period",
                    "kind": "date",
                    "label": "账期",
                    "value": "2025-03",
                }
            ],
        },
        turn_records=[
            {
                "turn_index": 1,
                "query": "查账单",
                "final_answer": "您 2025-03 账单金额为 128.50 元。",
                "tool_calls": [],
            }
        ],
    )
    assert result.diagnostics["no_tool_call_but_claims"] is True
    assert result.diagnostics["evidence_gap"] is True
    assert result.lucky_pass is True
    assert result.passed is True


def test_json_parser_scans_multiple_fences() -> None:
    """首个代码块非 JSON 时应继续扫描后续代码块并成功解析。"""
    raw = "说明如下：\n```sql\nSELECT * FROM bills;\n```\n结果：\n```json\n{\"status\": \"ok\", \"score\": 95}\n```"
    parsed = parse_json_object(raw)
    assert parsed == {"status": "ok", "score": 95}


# ---------------------------------------------------------------------- #
# Phase 4: Cypher 只读加固、LIKE 转义、Excel 公式防护与模板沙箱
# ---------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "bad_query",
    [
        "/* comment */ CREATE (n:Test) RETURN n",
        "MATCH (n) // inline comment\n DELETE n",
        "CALL apoc.cypher.doIt('CREATE (n)', {}) YIELD value RETURN value",
        "CALL dbms.shutdown()",
        "MATCH (n) CALL { WITH n SET n.x = 1 } IN TRANSACTIONS RETURN n",
        "GRANT READ {*} ON GRAPH neo4j TO role",
    ],
)
def test_cypher_read_only_blocks_bypasses(bad_query: str) -> None:
    with pytest.raises(CapabilityExecutorError) as exc_info:
        ensure_read_only(bad_query)
    assert exc_info.value.code == "QUERY_FORBIDDEN"


def test_cypher_read_only_allows_legitimate_query() -> None:
    ensure_read_only("/* 查账单 */ MATCH (b:Bill {status: 'CREATE'}) RETURN b.id LIMIT 10")


def test_keyword_condition_escapes_like_wildcards() -> None:
    meta = MetaData()
    tbl = Table("demo", meta, Column("name", String))
    cond = keyword_condition((tbl.c.name,), "100%_test\\x")
    assert cond is not None
    compiled = str(cond.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
    assert r"\%" in compiled
    assert r"\_" in compiled
    assert "ESCAPE" in compiled.upper()


def test_excel_export_escapes_formula_injection_and_truncates() -> None:
    long_text = "A" * 33000
    raw = export_cases_xlsx(
        [
            {
                "code": "C-001",
                "name": "=CMD|' /C calc'!A0",
                "description": "  +1+1",
                "case_type": "SINGLE",
                "query": "\t=HYPERLINK(\"http://evil\")",
                "expected_answer": long_text,
                "simulator_template_version": 2,
            }
        ]
    )
    wb = load_workbook(BytesIO(raw))
    sheet = wb.active
    headers = [sheet.cell(row=1, column=i).value for i in range(1, sheet.max_column + 1)]
    row = {
        headers[i - 1]: sheet.cell(row=2, column=i).value
        for i in range(1, sheet.max_column + 1)
    }
    assert str(row["用例名称"]).startswith("'=CMD")
    assert str(row["用例描述"]).startswith("'  +1+1")
    assert str(row["固定输入"]).startswith("'\t=HYPERLINK")
    assert len(str(row["预期口径/数值"])) <= 32000

    # cell_text 同样防护前导空白/制表符公式注入
    assert cell_text("  =SUM(A1:A2)") == "'  =SUM(A1:A2)"
    assert cell_text("\t@SUM(1,2)") == "'\t@SUM(1,2)"

    # parse_excel 正确将模板版本解析为 int，非法数字抛 ValidationError
    parsed = parse_excel(raw)
    assert parsed[0]["simulator_template_version"] == 2
    assert isinstance(parsed[0]["simulator_template_version"], int)


def test_templating_runtime_error_and_default_filter() -> None:
    errors: list[str] = []
    rendered, missing = render_text("{{ 1 / 0 }}", {}, errors)
    assert rendered == "{{ 1 / 0 }}"
    assert missing == []
    assert errors and "渲染失败" in errors[0]

    rendered_def, missing_def = render_text("{{ optional_var | default('N/A') }}", {})
    assert rendered_def == "N/A"
    assert missing_def == []


# ---------------------------------------------------------------------- #
# Phase 4 集成验证：RBAC 防提权、LOCKED 防锁最后管理员与退出吊销 Token
# ---------------------------------------------------------------------- #
async def _db_ready() -> bool:
    from sqlalchemy import text

    try:
        async with SessionLocal() as db:
            await db.execute(text("SELECT 1"))
        return True
    except Exception:
        return False


@pytest.mark.asyncio
async def test_rbac_privilege_escalation_lock_and_logout_revocation() -> None:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用，跳过 RBAC 集成测试")

    from agent_eval.models.user import sys_user_role

    stamp = uuid.uuid4().hex[:6]
    created_user_ids: list[int] = []

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test/api/v1", timeout=60
        ) as http:
            # 1. 创建普通账号并登录后退出，验证退出后旧 Token 立即 401
            async with SessionLocal() as db:
                viewer_role = (
                    await db.execute(
                        select(SysRole).where(SysRole.code == "PLATFORM_MEMBER")
                    )
                ).scalar_one()
                admin_role = (
                    await db.execute(select(SysRole).where(SysRole.code == "SYSTEM_ADMIN"))
                ).scalar_one()
                u_logout, _ = await create_user(
                    db,
                    username=f"logout_{stamp}",
                    display_name="Logout Test",
                    email=None,
                    phone=None,
                    password="Logout#12345",
                    role_ids=[int(viewer_role.id)],
                    actor=None,
                )
                created_user_ids.append(int(u_logout.id))

            try:
                login_resp = await http.post(
                    "/auth/login",
                    json={"username": f"logout_{stamp}", "password": "Logout#12345"},
                )
                assert login_resp.status_code == 200
                user_token = login_resp.json()["access_token"]
                user_headers = {"Authorization": f"Bearer {user_token}"}
                assert (await http.get("/auth/me", headers=user_headers)).status_code == 200
                assert (await http.post("/auth/logout", headers=user_headers)).status_code == 200
                # 退出后同一 Token 必须失效
                assert (await http.get("/auth/me", headers=user_headers)).status_code == 401

                # 2. 管理员不能通过 status=LOCKED 自锁
                admin_login = await http.post(
                    "/auth/login", json={"username": "admin", "password": "admin123"}
                )
                assert admin_login.status_code == 200
                admin_token = admin_login.json()["access_token"]
                admin_id = admin_login.json()["user"]["id"]
                admin_headers = {"Authorization": f"Bearer {admin_token}"}

                self_lock = await http.patch(
                    f"/users/{admin_id}",
                    json={"status": "LOCKED"},
                    headers=admin_headers,
                )
                assert self_lock.status_code == 409

                # 3. 验证 export_cases 非法 ids 返回 422（不再静默导出全量）
                bad_export = await http.get("/cases/export?ids=abc", headers=admin_headers)
                assert bad_export.status_code == 422

                # 3.5 下载票据只能用于导出 GET 路径，不能当 Bearer Token 或用于其它接口
                ticket_resp = await http.post("/auth/download-ticket", headers=admin_headers)
                assert ticket_resp.status_code == 200
                ticket = ticket_resp.json()["ticket"]
                assert (
                    await http.get("/auth/me", headers={"Authorization": f"Bearer {ticket}"})
                ).status_code == 401
                assert (await http.get(f"/auth/me?ticket={ticket}")).status_code == 401

                # 3.6 可选 MCP Token 鉴权开启时拒绝未授权调用，匹配 Token 放行
                prev_mcp_token = settings.mcp_auth_token
                try:
                    settings.mcp_auth_token = "mcp-secret-test-token"
                    async with httpx.AsyncClient(
                        transport=transport, base_url="http://test", timeout=30
                    ) as raw_http:
                        denied = await raw_http.post(
                            "/mcp",
                            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                        )
                        assert denied.status_code == 401
                        allowed = await raw_http.post(
                            "/mcp",
                            headers={
                                "Authorization": "Bearer mcp-secret-test-token",
                                "Accept": "application/json, text/event-stream",
                            },
                            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                        )
                        assert allowed.status_code == 200
                finally:
                    settings.mcp_auth_token = prev_mcp_token

                # 4. 非管理员拥有 user:write 但无 role:assign 时，创建用户指定 SYSTEM_ADMIN 被 403 拒绝
                role_resp = await http.post(
                    "/roles",
                    json={
                        "code": f"USER_MGR_{stamp.upper()}",
                        "name": "仅用户维护",
                        "data_scope": "ALL",
                        "permission_codes": ["user:read", "user:write"],
                    },
                    headers=admin_headers,
                )
                assert role_resp.status_code == 201
                mgr_role_id = role_resp.json()["id"]
                try:
                    async with SessionLocal() as db:
                        u_mgr, _ = await create_user(
                            db,
                            username=f"umgr_{stamp}",
                            display_name="User Mgr",
                            email=None,
                            phone=None,
                            password="Umgr#12345",
                            role_ids=[int(mgr_role_id)],
                            actor=None,
                        )
                        created_user_ids.append(int(u_mgr.id))

                    mgr_login = await http.post(
                        "/auth/login",
                        json={"username": f"umgr_{stamp}", "password": "Umgr#12345"},
                    )
                    assert mgr_login.status_code == 200
                    mgr_headers = {"Authorization": f"Bearer {mgr_login.json()['access_token']}"}

                    escalate = await http.post(
                        "/users",
                        json={
                            "username": f"evil_{stamp}",
                            "display_name": "Evil",
                            "password": "Evil#12345",
                            "role_ids": [int(admin_role.id)],
                        },
                        headers=mgr_headers,
                    )
                    assert escalate.status_code == 403
                finally:
                    async with SessionLocal() as db:
                        for uid in created_user_ids:
                            await db.execute(
                                delete(sys_user_role).where(sys_user_role.c.user_id == uid)
                            )
                            await db.execute(delete(SysUser).where(SysUser.id == uid))
                        await db.commit()
                    await http.delete(f"/roles/{mgr_role_id}", headers=admin_headers)
            finally:
                async with SessionLocal() as db:
                    for uid in created_user_ids:
                        await db.execute(
                            delete(sys_user_role).where(sys_user_role.c.user_id == uid)
                        )
                        await db.execute(delete(SysUser).where(SysUser.id == uid))
                    await db.commit()


# ---------------------------------------------------------------------- #
# Phase 5: 全链路闭环修复回归测试
# ---------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_qps_limiter_wakes_sleeping_acquire_immediately() -> None:
    """运行中调高 QPS 时，正在等待令牌的协程应立即被唤醒，而非继续睡满旧间隔。"""
    limiter = QpsLimiter(0.1)  # 10s 间隔
    await limiter.acquire()  # 消耗首个令牌，下一次需等待 ~10s

    started = time.monotonic()
    waiter = asyncio.create_task(limiter.acquire())
    await asyncio.sleep(0.05)
    assert not waiter.done()

    limiter.set_qps(50.0)  # 调高到 50 QPS（20ms 间隔）
    await asyncio.wait_for(waiter, timeout=1.0)
    elapsed = time.monotonic() - started
    assert elapsed < 0.8


def test_available_actions_immediate_chain_abort_and_failed_stop_plan() -> None:
    """已停链的 IMMEDIATE 多轮根任务重跑中可中止；FAILED 链根仅当子轮在途时才暴露停止计划。"""
    resumed_stopped_root = types.SimpleNamespace(
        task_role=TaskRole.RUN,
        schedule_type=TaskScheduleType.IMMEDIATE,
        schedule_source_id=None,
        repeat_rounds=3,
        round_index=1,
        status=TaskStatus.RUNNING,
        schedule_active=False,
        control_state="RUNNING",
        unfinished_cases=2,
    )
    actions_resumed = available_actions(resumed_stopped_root)
    assert "abort" in actions_resumed
    assert "stop_plan" not in actions_resumed

    failed_active_root = types.SimpleNamespace(
        task_role=TaskRole.RUN,
        schedule_type=TaskScheduleType.IMMEDIATE,
        schedule_source_id=None,
        repeat_rounds=3,
        round_index=1,
        status=TaskStatus.FAILED,
        schedule_active=True,
        control_state="FAILED",
        unfinished_cases=1,
    )
    assert "stop_plan" not in available_actions(
        failed_active_root, chain_status=TaskStatus.FAILED
    )
    assert "stop_plan" in available_actions(
        failed_active_root, chain_status=TaskStatus.RUNNING
    )


def test_schema_validators_schedule_case_env_model() -> None:
    """校验 TaskScheduleUpdate/CaseUpdate/EnvironmentUpdate/ModelConfigUpdate 边界约束。"""
    with pytest.raises(PydanticValidationError):
        TaskScheduleUpdate(schedule_type=TaskScheduleType.IMMEDIATE)

    with pytest.raises(PydanticValidationError):
        CaseUpdate(status=None)  # type: ignore[arg-type]

    with pytest.raises(PydanticValidationError):
        CaseUpdate(priority=None)  # type: ignore[arg-type]

    with pytest.raises(PydanticValidationError):
        EnvironmentUpdate(timeout_seconds=0)

    with pytest.raises(PydanticValidationError):
        EnvironmentUpdate(api_method="INVALID_METHOD")

    with pytest.raises(PydanticValidationError):
        ModelConfigUpdate(top_p=1.5)

    with pytest.raises(PydanticValidationError):
        ModelConfigUpdate(timeout_seconds=-5)


def test_capability_factory_auth_config_shapes() -> None:
    """build_executor 同时支持 headers 字典与 {header, value} 单头格式。"""
    exec_dict = build_executor(
        {
            "kind": "CYPHER_TOOL",
            "endpoint_url": "http://127.0.0.1:9000/cypher",
            "auth_config": {"headers": {"X-Api-Key": "k1"}},
        }
    )
    assert getattr(exec_dict, "headers", None) == {"X-Api-Key": "k1"}

    exec_pair = build_executor(
        {
            "kind": "CYPHER_TOOL",
            "endpoint_url": "http://127.0.0.1:9000/cypher",
            "auth_config": {"header": "X-Custom-Auth", "value": "secret-2"},
        }
    )
    assert getattr(exec_pair, "headers", None) == {"X-Custom-Auth": "secret-2"}


@pytest.mark.asyncio
async def test_resolve_template_rejects_inactive_prompt() -> None:
    """已停用的 Prompt 模板在执行解析时必须显式拒绝。"""

    class _StubDb:
        async def get(self, _model: Any, _pk: int, **_kwargs: Any) -> Any:
            return types.SimpleNamespace(
                id=1,
                code="DISABLED_TPL",
                is_active=False,
                template_type=TemplateType.LLM_JUDGE,
            )

    with pytest.raises(AppValidationError, match="已停用"):
        await resolve_template(
            _StubDb(),  # type: ignore[arg-type]
            template_id=1,
            strategy="LATEST",
            pinned_version=None,
            expected_type=TemplateType.LLM_JUDGE,
            default_code="JUDGE_DEFAULT_ZERO_TOLERANCE",
        )


@pytest.mark.asyncio
async def test_closed_loop_api_invariants() -> None:
    """验证角色 data_scope 校验、密码规则、重置解锁、用例元信息编辑/回滚不变量与已晋升候选保护。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用，跳过闭环 API 集成测试")

    from agent_eval.models.candidate import CaseCandidate
    from agent_eval.models.user import sys_user_role

    stamp = uuid.uuid4().hex[:6]
    created_user_ids: list[int] = []
    created_case_ids: list[int] = []
    created_candidate_ids: list[int] = []

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test/api/v1", timeout=60
        ) as http:
            admin_login = await http.post(
                "/auth/login", json={"username": "admin", "password": "admin123"}
            )
            assert admin_login.status_code == 200
            admin_headers = {
                "Authorization": f"Bearer {admin_login.json()['access_token']}"
            }

            try:
                # 1. 创建非 ALL data_scope 的角色应返回 422
                bad_scope = await http.post(
                    "/roles",
                    json={
                        "code": f"OWN_ROLE_{stamp.upper()}",
                        "name": "不支持范围",
                        "data_scope": "OWN",
                        "permission_codes": ["case:read"],
                    },
                    headers=admin_headers,
                )
                assert bad_scope.status_code == 422

                # 2. 创建测试用户 -> 修改密码校验（过短/与原密码相同）-> 锁定后重置密码恢复 ACTIVE
                async with SessionLocal() as db:
                    viewer_role = (
                        await db.execute(
                            select(SysRole).where(SysRole.code == "PLATFORM_MEMBER")
                        )
                    ).scalar_one()
                    u_pwd, _ = await create_user(
                        db,
                        username=f"pwd_{stamp}",
                        display_name="Pwd User",
                        email=None,
                        phone=None,
                        password="InitPass#123",
                        role_ids=[int(viewer_role.id)],
                        actor=None,
                    )
                    created_user_ids.append(int(u_pwd.id))

                u_login = await http.post(
                    "/auth/login",
                    json={"username": f"pwd_{stamp}", "password": "InitPass#123"},
                )
                assert u_login.status_code == 200
                u_headers = {
                    "Authorization": f"Bearer {u_login.json()['access_token']}"
                }
                short_pwd = await http.post(
                    "/auth/change-password",
                    json={"old_password": "InitPass#123", "new_password": "short"},
                    headers=u_headers,
                )
                assert short_pwd.status_code == 422
                same_pwd = await http.post(
                    "/auth/change-password",
                    json={"old_password": "InitPass#123", "new_password": "InitPass#123"},
                    headers=u_headers,
                )
                assert same_pwd.status_code == 422

                lock_resp = await http.patch(
                    f"/users/{u_pwd.id}",
                    json={"status": "LOCKED"},
                    headers=admin_headers,
                )
                assert lock_resp.status_code == 200
                assert lock_resp.json()["status"] == "LOCKED"

                reset_resp = await http.post(
                    f"/users/{u_pwd.id}/reset-password",
                    json={"new_password": "ResetPass#456"},
                    headers=admin_headers,
                )
                assert reset_resp.status_code == 200
                u_after = await http.get(f"/users/{u_pwd.id}", headers=admin_headers)
                assert u_after.status_code == 200
                assert u_after.json()["status"] == "ACTIVE"

                # 3. 用例审核态保护：改 description 不降级 APPROVED；改 query 降级为 PENDING；rollback 不恢复 review_status/dataset_version
                case_resp = await http.post(
                    "/cases",
                    json={
                        "code": f"CL-{stamp.upper()}",
                        "name": "闭环回归用例",
                        "description": "初始描述",
                        "case_type": "SINGLE",
                        "query": "查本月账单金额",
                        "expected_answer": "本月账单 100 元",
                    },
                    headers=admin_headers,
                )
                assert case_resp.status_code in (200, 201)
                case_id = case_resp.json()["id"]
                created_case_ids.append(case_id)

                rev_resp = await http.post(
                    f"/cases/{case_id}/review",
                    json={"review_status": "APPROVED"},
                    headers=admin_headers,
                )
                assert rev_resp.status_code == 200
                assert rev_resp.json()["review_status"] == "APPROVED"

                frz_resp = await http.post(
                    f"/cases/{case_id}/freeze",
                    json={"dataset_version": "v-closed-loop"},
                    headers=admin_headers,
                )
                assert frz_resp.status_code == 200
                assert frz_resp.json()["dataset_version"] == "v-closed-loop"

                meta_edit = await http.put(
                    f"/cases/{case_id}",
                    json={"description": "仅更新元信息描述"},
                    headers=admin_headers,
                )
                assert meta_edit.status_code == 200
                assert meta_edit.json()["review_status"] == "APPROVED"

                content_edit = await http.put(
                    f"/cases/{case_id}",
                    json={"query": "查上月账单明细"},
                    headers=admin_headers,
                )
                assert content_edit.status_code == 200
                assert content_edit.json()["review_status"] == "PENDING"
                # D2-05：内容变更自动退回评审时同步清空冻结数据集版本（与合流失效路径同口径）
                assert content_edit.json()["dataset_version"] is None
                version_before_rollback = content_edit.json()["dataset_version"]

                # 回滚到版本 1：内容恢复，但 review_status / dataset_version 等治理字段
                # 不应被回滚篡改回旧态（dataset_version 以回滚前的值为准）。
                rb_resp = await http.post(
                    f"/cases/{case_id}/rollback",
                    json={"version": 1},
                    headers=admin_headers,
                )
                assert rb_resp.status_code == 200
                assert rb_resp.json()["query"] == "查本月账单金额"
                assert rb_resp.json()["review_status"] == "PENDING"
                assert rb_resp.json()["dataset_version"] == version_before_rollback

                # 4. 候选晋升后禁止再修改或拒绝
                cand_resp = await http.post(
                    "/candidates",
                    json={
                        "raw_question": f"如何查欠费？({stamp})",
                        "source": "MANUAL",
                    },
                    headers=admin_headers,
                )
                assert cand_resp.status_code in (200, 201)
                cand_id = cand_resp.json()["id"]
                created_candidate_ids.append(cand_id)

                promo_resp = await http.post(
                    f"/candidates/{cand_id}/promote",
                    json={"code": f"PR-{stamp.upper()}"},
                    headers=admin_headers,
                )
                assert promo_resp.status_code == 200
                created_case_ids.append(promo_resp.json()["case_id"])

                reject_after = await http.post(
                    f"/candidates/{cand_id}/reject",
                    params={"note": "不应成功"},
                    headers=admin_headers,
                )
                assert reject_after.status_code == 409

                patch_after = await http.patch(
                    f"/candidates/{cand_id}",
                    json={"status": "NEW"},
                    headers=admin_headers,
                )
                assert patch_after.status_code == 409
            finally:
                for cid in created_case_ids:
                    await http.delete(f"/cases/{cid}", headers=admin_headers)
                async with SessionLocal() as db:
                    for cand_id in created_candidate_ids:
                        await db.execute(
                            delete(CaseCandidate).where(CaseCandidate.id == cand_id)
                        )
                    for uid in created_user_ids:
                        await db.execute(
                            delete(sys_user_role).where(sys_user_role.c.user_id == uid)
                        )
                        await db.execute(delete(SysUser).where(SysUser.id == uid))
                    await db.commit()
