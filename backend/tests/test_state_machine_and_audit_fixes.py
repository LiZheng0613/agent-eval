"""端到端状态机、适配/判分/LLM 与安全/RBAC/IO 重构回归测试。"""

from __future__ import annotations

import types
import uuid
from io import BytesIO
from typing import Any

import httpx
import pytest
from openpyxl import load_workbook
from sqlalchemy import Column, MetaData, String, Table, delete, select
from sqlalchemy.dialects import postgresql

from billing_qa.core.control_store import ControlStore
from billing_qa.core.event_bus import EventBus
from billing_qa.core.search import keyword_condition
from billing_qa.db.session import SessionLocal
from billing_qa.main import app
from billing_qa.models.enums import TaskScheduleType, TaskStatus
from billing_qa.models.user import SysRole, SysUser
from billing_qa.schemas.case import FactAtom, ResponseContract
from billing_qa.services.adapter.sse import SseResult, _merge_frame
from billing_qa.services.auth.service import create_user
from billing_qa.services.capability.executors.base import CapabilityExecutorError
from billing_qa.services.capability.executors.cypher_tool import ensure_read_only
from billing_qa.services.engine import metrics as metrics_mod
from billing_qa.services.engine.metrics import LatestExecutionSummary, compute_task_metrics
from billing_qa.services.engine.state_machine import (
    is_executed_one_shot_schedule,
    is_plan_container,
    resolve_case_retry_outcome,
)
from billing_qa.services.grading.answer_grader import grade_answer
from billing_qa.services.grading.behavior import detect_behavior
from billing_qa.services.grading.matchers import match_banned, match_fact
from billing_qa.services.io.excel import export_cases_xlsx, parse_excel
from billing_qa.services.io.execution_excel import cell_text
from billing_qa.services.llm.json_parser import parse_json_object
from billing_qa.services.templating.engine import render_text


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


def test_state_machine_plan_container_and_one_shot_schedule() -> None:
    """区分周期计划容器、多轮定时计划容器与已执行的单次定时任务。"""
    daily_plan = types.SimpleNamespace(
        schedule_type=TaskScheduleType.DAILY,
        repeat_rounds=1,
        status=TaskStatus.SCHEDULED,
        started_at=None,
    )
    assert is_plan_container(daily_plan) is True
    assert is_executed_one_shot_schedule(daily_plan) is False

    multi_round_scheduled = types.SimpleNamespace(
        schedule_type=TaskScheduleType.SCHEDULED,
        repeat_rounds=3,
        status=TaskStatus.SCHEDULED,
        started_at=None,
    )
    assert is_plan_container(multi_round_scheduled) is True
    assert is_executed_one_shot_schedule(multi_round_scheduled) is False

    executed_one_shot = types.SimpleNamespace(
        schedule_type=TaskScheduleType.SCHEDULED,
        repeat_rounds=1,
        status=TaskStatus.ABORTED,
        started_at="2026-01-01T00:00:00",
    )
    assert is_plan_container(executed_one_shot) is False
    assert is_executed_one_shot_schedule(executed_one_shot) is True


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

    from billing_qa.models.user import sys_user_role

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
                    await db.execute(select(SysRole).where(SysRole.code == "VIEWER"))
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
