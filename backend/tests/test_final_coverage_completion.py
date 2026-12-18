"""阶段二 §2.2 后端核心链路单元/集成缺口补齐。

覆盖：
1. SSE / 评分 / normalize 边界矩阵；
2. Triage SQL 下推、大规模等价性与多环境 BALANCE 负载；
3. MCP 全 42 工具 + 资源契约对齐、mask_secrets=False 确认矩阵、
   manage_case_flow(ignore_upstream) 三种 scope 组合；
4. GET /environments/domain-templates 跨阶段脱敏与 environment:secret_read
   正反向权限闭环；Telemetry .secrets.enc 损坏/密钥轮换时 executor._finalize
   终态保护与 telemetry/scheduler fail-closed 全链路。
"""

from __future__ import annotations

import contextlib
import json
import re
import uuid
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy import delete, event, func, select, update
from test_arch007_mcp import ALL_TOOL_NAMES, FakeClient
from test_rbac_and_onboarding import _login, _make_user

from agent_eval.core import crypto as crypto_module
from agent_eval.core.config import settings
from agent_eval.core.context import (
    CurrentUser,
    mcp_actor_id_var,
    mcp_scopes_var,
    mcp_token_id_var,
    mcp_token_scope_type_var,
    project_context,
)
from agent_eval.core.crypto import encrypt_value
from agent_eval.core.security import hash_password
from agent_eval.db.base import now
from agent_eval.db.session import SessionLocal, engine, open_bypass_session
from agent_eval.main import app
from agent_eval.mcp.client import BackendError
from agent_eval.mcp.tools import executions as executions_tool
from agent_eval.mcp.tools import filter_tools_for_token
from agent_eval.mcp.tools import infra as infra_tool
from agent_eval.mcp.tools.case_flow import manage_case_flow_impl
from agent_eval.models.case_triage import CaseTriage, CaseTriageEvent
from agent_eval.models.environment import Environment, EnvironmentVariable
from agent_eval.models.execution import ExecutionRecord, JudgeResult
from agent_eval.models.gold_query import FactResult
from agent_eval.models.task import BatchTask
from agent_eval.models.test_case import TestCase
from agent_eval.models.user import SysRole, SysUser, sys_user_role
from agent_eval.models.workspace import AgentDomain, Project, ProjectMember
from agent_eval.schemas.case import AnswerEnvelope, FactAtom
from agent_eval.schemas.case_flow import UpstreamDiff
from agent_eval.schemas.triage import TriageBulkIn
from agent_eval.services.adapter.sse import MAX_SSE_LINE_BYTES, consume_sse
from agent_eval.services.engine.executor import CaseExecutor, RunOutcome, _RunProgress
from agent_eval.services.grading import normalize as grading_normalize
from agent_eval.services.grading.extras import (
    _date_units,
    _ungrounded_dates,
    classify_extras,
)
from agent_eval.services.grading.matchers import (
    _canonical_dates,
    _full_dates,
    match_banned,
    match_fact,
)
from agent_eval.services.grading.normalize import (
    contains_any,
    contains_any_unnegated,
    normalize_text,
)
from agent_eval.services.storage.trace_store import trace_store
from agent_eval.services.telemetry import scheduler as telemetry_scheduler
from agent_eval.services.telemetry.refresh_guard import (
    RUNTIME_SECRETS_PRESENT_REASON,
    telemetry_refresh_block_reason,
)
from agent_eval.services.triage import service as triage_service

BASE = "http://t/api/v1"


# --------------------------------------------------------------------------- #
# 公共辅助
# --------------------------------------------------------------------------- #
async def _require_db() -> None:
    try:
        async with SessionLocal() as db:
            await db.execute(select(func.now()))
    except Exception:
        pytest.skip("PostgreSQL 不可用，跳过落库集成测试")


async def _project_info() -> dict[str, Any]:
    async with open_bypass_session() as db:
        row = (
            await db.execute(
                select(Project, AgentDomain)
                .join(AgentDomain, AgentDomain.id == Project.domain_id)
                .where(Project.code == "ask-bill-dev")
            )
        ).one()
        project, domain = row
        return {
            "id": int(project.id),
            "stage": str(project.stage or "DEV"),
            "domain_id": int(project.domain_id),
            "domain_code": str(domain.code),
        }


def _sse_response(chunks: list[bytes]) -> Any:
    class _Response:
        def __init__(self) -> None:
            self._chunks = chunks

        async def aiter_bytes(self):
            for chunk in self._chunks:
                yield chunk

    return _Response()


# --------------------------------------------------------------------------- #
# 1. SSE / 评分 / 归一化边界矩阵
# --------------------------------------------------------------------------- #
async def test_sse_scalar_plain_and_structured_frames_mixed_matrix() -> None:
    result = await consume_sse(
        _sse_response(
            [
                b"data: 100\n\n",
                b"data: true\n\n",
                b'data: "hello"\n\n',
                b"data: null\n\n",
                b"data: \xe5\x85\x83\n\n",  # 元
                b"data: line1\ndata: line2\n\n",
                b'data: {"choices":[{"delta":{"content":"A"}}]}\n\n',
                # 结构化 JSON 已出现后，标量 JSON 帧仍是合法内容而非 malformed
                b"data: 42\n\n",
                b"data: false\n\n",
                b'data: "tail"\n\n',
                b"data: null\n\n",
                # 多行 data: 每行均为结构化 JSON：逐行解析且不误计 malformed
                b'data: {"choices":[{"delta":{"content":"B"}}]}\n'
                b'data: {"choices":[{"delta":{"content":"C"}}]}\n\n',
            ]
        ),
        started_at=0.0,
    )
    assert result.malformed_frames == 0
    assert result.total_frames == 3
    assert [frame["choices"][0]["delta"]["content"] for frame in result.frames] == [
        "A",
        "B",
        "C",
    ]
    assert result.content == "100Truehello元line1\nline2A42FalsetailBC"
    assert "元" in result.content and "line1\nline2" in result.content


async def test_sse_scalar_after_structured_does_not_add_malformed_but_broken_frames_do() -> None:
    result = await consume_sse(
        _sse_response(
            [
                b'data: {"choices":[{"delta":{"content":"A"}}]}\n\n',
                b"data: 42\n\n",
                b'data: {"broken": \n\n',
                b"data: broken_plain_tail\n\n",
            ]
        ),
        started_at=0.0,
    )
    # 一个结构化 JSON-like 损坏帧 + 一个结构化后的纯文本尾帧都计入 malformed；
    # 中间的标量 42 不得额外增加 malformed。
    assert result.malformed_frames == 2
    assert result.content == "A42"
    assert result.total_frames == 1


async def test_sse_truncated_line_scalar_not_malformed_and_json_like_truncation_is() -> None:
    plain = await consume_sse(
        _sse_response(
            [
                b"data: " + b"x" * (MAX_SSE_LINE_BYTES + 64) + b"\n\n",
                b"data: 123\n\n",
                b"data: 456\n\n",
            ]
        ),
        started_at=0.0,
    )
    assert plain.line_truncated is True
    assert plain.malformed_frames == 0
    assert plain.content.endswith("123456")
    assert len(plain.content) > MAX_SSE_LINE_BYTES - 1024

    structured = await consume_sse(
        _sse_response(
            [
                b'data: {"choices": [' + b"x" * (MAX_SSE_LINE_BYTES + 64) + b"\n\n",
                b"data: 999\n\n",
            ]
        ),
        started_at=0.0,
    )
    assert structured.line_truncated is True
    assert structured.malformed_frames == 1
    assert structured.content == "999"


def test_date_boundaries_and_exotic_formats_matchers_and_extras_agree() -> None:
    # 数字边界：不从超长数字串 / 编号中切片出完整日期或假账期，也不得子串命中。
    for text in ("账期2025-03-051 结束", "编号12025-03-05"):
        assert _full_dates(text) == set()
        assert "2025-03-05" not in _full_dates(text)
        assert _canonical_dates(text) == set()
    assert _date_units("2025-03-051") == set()
    assert _date_units("12025-03-05") == set()
    banned_boundary = FactAtom(id="b", kind="date", value="2025-03-05")
    for text in ("账期2025-03-051 结束", "编号12025-03-05"):
        assert match_banned(banned_boundary, text) is None
        assert (
            match_fact(banned_boundary, text, [], is_gate=True).passed is False
        )

    # 中文 / 斜杠 / 全角 / 年月日期：matchers 与 extras._ungrounded_dates 同时通过。
    atom = [{"kind": "date", "value": "2026-10-31", "text": "2026年10月31日"}]
    expected_values = (
        "2026-10-31",
        "2026/10/31",
        "2026年10月31日",
        "2026．10．31",
        "２０２６年１０月３１日",
        "2026—10—31",
        "2026-10",
        "2026年10月",
    )
    for expected in expected_values:
        fact = FactAtom(id="due", kind="date", label="到期日", value=expected)
        outcome = match_fact(
            fact, "到期日为 2026年10月31日，请按期处理。", [], is_gate=True
        )
        assert outcome.passed is True, expected
        assert _ungrounded_dates(atom, [fact]) == [], expected
        assert _ungrounded_dates(atom, [], strict=True) == ["2026年10月31日"]

    # 负向对照：不同日期 / 不同月份在 matchers 与 extras 两边都拒绝。
    other_day = [{"kind": "date", "value": "2026-10-15", "text": "2026-10-15"}]
    day_fact = FactAtom(id="due", kind="date", value="2026-10-31")
    assert match_fact(day_fact, "到期日 2026-10-15", [], is_gate=True).passed is False
    assert _ungrounded_dates(other_day, [day_fact]) == ["2026-10-15"]

    other_month = [{"kind": "date", "value": "2026-11-01", "text": "2026-11-01"}]
    month_fact = FactAtom(id="due", kind="date", value="2026-10")
    assert match_fact(month_fact, "到期日 2026-11-01", [], is_gate=True).passed is False
    assert _ungrounded_dates(other_month, [month_fact]) == ["2026-11-01"]

    # malformed 边界日期不被 extras 当作目标完整日期锚定。
    target = FactAtom(id="due", kind="date", value="2025-03-05")
    for malformed_text in ("12025-03-05", "2025-03-051"):
        malformed = [
            {"kind": "date", "value": malformed_text, "text": malformed_text}
        ]
        assert _ungrounded_dates(malformed, [target]) == [malformed_text]

    # 严格扩展模式：全角中文日期有据放行，无锚点仍判 unsupported。
    envelope = AnswerEnvelope(
        must=[
            FactAtom(id="amount", kind="scalar", label="账单金额", value=100, unit="CNY"),
            FactAtom(id="due", kind="date", label="到期日", value="２０２６年１０月３１日"),
        ],
        extras_policy="strict",
    )
    answer = "本期账单金额 100 元，到期日 2026年10月31日。"
    items = classify_extras(answer, envelope, list(envelope.must), [])
    assert not any(item.kind == "unsupported" for item in items)
    assert any(item.kind == "grounded" for item in items)
    empty_anchor = AnswerEnvelope(must=[], extras_policy="strict")
    strict_items = classify_extras(
        "到期日 2026年10月31日。", empty_anchor, [], []
    )
    assert [item.kind for item in strict_items] == ["unsupported"]


def test_normalize_fullwidth_punctuation_consistency_across_grading_paths() -> None:
    for ascii_text, fullwidth_text in (
        ("3.5", "3．5"),
        ("A-B", "A－B"),
        ("X_Y", "X＿Y"),
        ("A.B", "A．B"),
    ):
        assert normalize_text(fullwidth_text) == normalize_text(ascii_text)
        assert contains_any(f"值 {fullwidth_text} 元", [ascii_text]) == ascii_text
        assert contains_any(f"值 {fullwidth_text} 元", ["不存在"]) is None

    # set 路径
    set_fact = FactAtom(
        id="set", kind="set", label="集合", values=["3.5", "a-b", "x_y"]
    )
    set_ok = match_fact(set_fact, "结果 3．5、A－B、X＿Y", [], is_gate=True)
    assert set_ok.passed is True
    assert set_ok.actual["missing"] == []
    set_missing = match_fact(set_fact, "结果 3．5、A－B", [], is_gate=True)
    assert set_missing.passed is False
    assert set_missing.actual["missing"] == ["x_y"]

    # text 路径
    text_fact = FactAtom(id="txt", kind="text", keywords=["a-b"], value=True)
    assert match_fact(text_fact, "编号 A－B", [], is_gate=True).passed is True
    assert match_fact(text_fact, "编号 A+C", [], is_gate=True).passed is False

    # require_name 路径
    named_fact = FactAtom(
        id="named", kind="set", label="A-B", values=["3.5"], require_name=True
    )
    named_ok = match_fact(named_fact, "A－B 数值 3．5", [], is_gate=True)
    assert named_ok.passed is True
    no_name = match_fact(named_fact, "数值 3．5", [], is_gate=True)
    assert no_name.passed is False and "名称" in no_name.reason
    wrong_value = match_fact(named_fact, "A－B 数值 4．5", [], is_gate=True)
    assert wrong_value.passed is False and "缺少" in wrong_value.reason

    # 禁用词 / 否定路径
    banned = FactAtom(id="ban", kind="text", value="x_y")
    assert match_banned(banned, "出现 X＿Y") == "x_y"
    assert match_banned(banned, "出现 Z_Z") is None
    assert contains_any_unnegated("含－税", ["含税"]) == "含税"
    assert contains_any_unnegated("不含 X＿Y", ["x_y"]) is None
    assert grading_normalize.normalize_for_token_match("3．5") == "3.5"


# --------------------------------------------------------------------------- #
# 2. Triage SQL 下推 / 大规模等价性 / 多环境 BALANCE
# --------------------------------------------------------------------------- #
async def _cleanup_task_tree(
    task_id: int | None,
    case_ids: list[int],
    *,
    env_ids: list[int] | None = None,
    user_ids: list[int] | None = None,
) -> None:
    async with open_bypass_session() as db:
        if task_id:
            triage_ids = select(CaseTriage.id).where(CaseTriage.task_id == task_id)
            await db.execute(
                delete(CaseTriageEvent).where(CaseTriageEvent.triage_id.in_(triage_ids))
            )
            await db.execute(
                delete(CaseTriage).where(CaseTriage.task_id == task_id)
            )
            await db.execute(
                delete(FactResult).where(
                    FactResult.execution_id.in_(
                        select(ExecutionRecord.id).where(
                            ExecutionRecord.task_id == task_id
                        )
                    )
                )
            )
            await db.execute(
                delete(JudgeResult).where(
                    JudgeResult.execution_id.in_(
                        select(ExecutionRecord.id).where(
                            ExecutionRecord.task_id == task_id
                        )
                    )
                )
            )
            await db.execute(
                delete(ExecutionRecord).where(ExecutionRecord.task_id == task_id)
            )
            await db.execute(delete(BatchTask).where(BatchTask.id == task_id))
        if case_ids:
            await db.execute(delete(TestCase).where(TestCase.id.in_(case_ids)))
        if env_ids:
            await db.execute(delete(Environment).where(Environment.id.in_(env_ids)))
        if user_ids:
            await db.execute(
                delete(ProjectMember).where(ProjectMember.user_id.in_(user_ids))
            )
            await db.execute(
                delete(sys_user_role).where(sys_user_role.c.user_id.in_(user_ids))
            )
            await db.execute(delete(SysUser).where(SysUser.id.in_(user_ids)))
        await db.commit()


def _fake_members(names: tuple[str, ...] = ("admin", "alice", "bob")) -> dict[str, dict]:
    return {
        name: {
            "display_name": name.title(),
            "role_code": "PROJECT_RUNNER",
            "role_name": "团队成员",
        }
        for name in names
    }


@pytest.mark.asyncio
async def test_triage_large_fixture_sql_pushdown_aggregations_and_filters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _require_db()
    project = await _project_info()
    marker = uuid.uuid4().hex[:8]
    n = 132
    base = datetime.now() - timedelta(hours=6)
    statuses = ["FAIL", "ERROR", "MAX_TURNS_EXCEEDED", "REPETITION_ABORT"]
    owners = ["admin", "alice", "bob", "ghost_owner", None, "admin"]
    tag_cycles: list[list[Any]] = [
        ["billing"],
        ["ops", "extra"],
        [" billing "],
        [],
        ["triage"],
        ["billing", "second"],
    ]
    case_ids: list[int] = []
    execution_ids: list[int] = []
    specs: list[dict[str, Any]] = []
    env_ids: list[int] = []
    task_id: int | None = None
    try:
        async with open_bypass_session() as db:
            env_a = Environment(
                project_id=project["id"],
                code=f"COV-TRIAGE-A-{marker}",
                name=f"triage env A {marker}",
                base_url="http://127.0.0.1:8002",
            )
            env_b = Environment(
                project_id=project["id"],
                code=f"COV-TRIAGE-B-{marker}",
                name=f"triage env B {marker}",
                base_url="http://127.0.0.1:8003",
            )
            db.add_all([env_a, env_b])
            await db.flush()
            env_a_id, env_b_id = int(env_a.id), int(env_b.id)
            env_ids = [env_a_id, env_b_id]

            task = BatchTask(
                project_id=project["id"],
                code=f"COV-TRIAGE-TASK-{marker}",
                name=f"COV triage task {marker}",
                status="COMPLETED",
                control_state="FINISHED",
                case_ids=[],
                total_cases=n,
                finished_cases=n,
                fail_count=n,
                concurrency=1,
                qps_limit=5.0,
                schedule_type="IMMEDIATE",
                schedule_active=False,
                created_by="admin",
                started_at=base - timedelta(hours=2),
                finished_at=base - timedelta(hours=1),
            )
            db.add(task)
            await db.flush()
            task_id = int(task.id)

            case_rows: list[TestCase] = []
            for i in range(n):
                case_rows.append(
                    TestCase(
                        project_id=project["id"],
                        code=f"COV-TRIAGE-CASE-{marker}-{i:03d}",
                        name=f"COV 大规模 triage 用例 {i} {marker}",
                        case_type="SINGLE",
                        status="ACTIVE",
                        priority="P1",
                        tags=list(tag_cycles[i % len(tag_cycles)]),
                        owner=owners[i % len(owners)],
                        current_version=1,
                        dedupe_hash=f"cov-triage-{marker}-{i:03d}",
                        expected_answer="ok",
                    )
                )
            db.add_all(case_rows)
            await db.flush()
            case_ids = [int(row.id) for row in case_rows]

            execution_rows: list[ExecutionRecord] = []
            for i in range(n):
                env_id = (env_a_id, env_b_id, None)[i % 3]
                status = statuses[i % len(statuses)]
                score = 10.0 if status == "ERROR" else (50.0 if i % 2 == 0 else 80.0)
                manual_issue = "SYSTEM" if i % 5 == 0 else ("CASE" if i % 7 == 0 else None)
                finished = base - timedelta(days=i % 10, minutes=i)
                if i in (10, 11, 12):
                    message = f"triage literal 100%_done\\path #{i}"
                elif i == 13:
                    message = "triage decoy 100Xdone path"
                elif i == 14:
                    message = "triage decoy 100 percent done path"
                else:
                    message = f"large fixture failure {i} {marker}"
                execution_rows.append(
                    ExecutionRecord(
                        project_id=project["id"],
                        project_stage=project["stage"],
                        trace_uid=f"trace-cov-triage-{marker}-{i}",
                        task_id=task_id,
                        case_id=case_ids[i],
                        case_version=1,
                        environment_id=env_id,
                        source="BATCH",
                        status=status,
                        pass_flag=False,
                        total_score=score,
                        turns_used=1,
                        error_kind="ENV" if i % 4 == 0 else "BUSINESS",
                        error_message=message,
                        manual_issue_type=manual_issue,
                        started_at=finished - timedelta(seconds=30),
                        finished_at=finished,
                    )
                )
            db.add_all(execution_rows)
            await db.flush()
            execution_ids = [int(row.id) for row in execution_rows]
            task.case_ids = case_ids
            await db.commit()

        for spec_index in (10, 11, 12):
            assert execution_ids[spec_index] > 0
        specs = [
            {
                "index": i,
                "env_id": (env_a_id, env_b_id, None)[i % 3],
                "status": statuses[i % len(statuses)],
                "score": 10.0
                if statuses[i % len(statuses)] == "ERROR"
                else (50.0 if i % 2 == 0 else 80.0),
                "owner": owners[i % len(owners)],
                "owner_username": owners[i % len(owners)]
                if owners[i % len(owners)] in {"admin", "alice", "bob"}
                else None,
                "tags": list(tag_cycles[i % len(tag_cycles)]),
                "manual_issue": "SYSTEM"
                if i % 5 == 0
                else ("CASE" if i % 7 == 0 else None),
                "finished_at": base - timedelta(days=i % 10, minutes=i),
                "case_id": case_ids[i],
                "execution_id": execution_ids[i],
            }
            for i in range(n)
        ]

        async def _fake_active_members(_db: Any, _project_id: int) -> dict[str, dict]:
            return _fake_members()

        monkeypatch.setattr(triage_service, "_active_members", _fake_active_members)

        # 先物化，再对确定子集设置阶段/issue_type 覆盖，构造完整统计矩阵。
        async with open_bypass_session() as db:
            task = await db.get(BatchTask, task_id)
            assert task is not None
            materialized, total = await triage_service.triage_items(
                db, task, allow_write=True, page_size=n + 10
            )
            assert total == n and len(materialized) == n
            for spec in specs:
                i = spec["index"]
                values: dict[str, Any] = {}
                if i % 11 == 0:
                    values = {"stage": "DONE", "issue_type": "SYSTEM", "closed_at": now()}
                elif i % 13 == 0:
                    values = {"stage": "IGNORED", "issue_type": None, "closed_at": now()}
                elif i % 17 == 0:
                    values = {"stage": "PENDING_VERIFY", "issue_type": None, "closed_at": None}
                if values:
                    spec["stage_override"] = values["stage"]
                    spec["issue_override"] = values["issue_type"]
                    await db.execute(
                        update(CaseTriage)
                        .where(CaseTriage.execution_id == spec["execution_id"])
                        .values(**values)
                    )
            await db.commit()

        # 独立期望模型（不复用服务 SQL 聚合）。
        member_names = {"admin", "alice", "bob"}
        expected_entries: list[dict[str, Any]] = []
        for spec in specs:
            assignee = spec["owner_username"]
            stage = "IN_PROGRESS" if assignee else "UNASSIGNED"
            if "stage_override" in spec:
                stage = spec["stage_override"]
            priority = (
                "P0"
                if spec["status"] == "ERROR"
                else ("P1" if spec["score"] < 60 else "P2")
            )
            sla = {"P0": 8, "P1": 24, "P2": 72}[priority]
            due_at = spec["finished_at"] + timedelta(hours=sla)
            triage_issue = spec.get("issue_override", spec["manual_issue"])
            effective_issue = spec["manual_issue"] or triage_issue or ""
            first_tag = None
            if spec["tags"]:
                first_tag = str(spec["tags"][0]).strip() or None
            expected_entries.append(
                {
                    "execution_id": spec["execution_id"],
                    "case_id": spec["case_id"],
                    "env_id": spec["env_id"],
                    "assignee": assignee,
                    "stage": stage,
                    "priority": priority,
                    "due_at": due_at,
                    "auto_assigned": bool(assignee),
                    "issue_type": effective_issue.strip().upper() or "UNKNOWN",
                    "tag": first_tag,
                    "finished_at": spec["finished_at"],
                }
            )

        def _expected_snapshot(entries: list[dict[str, Any]], ref_now: datetime) -> dict[str, Any]:
            stage_counts = {
                "UNASSIGNED": 0,
                "IN_PROGRESS": 0,
                "PENDING_VERIFY": 0,
                "DONE": 0,
                "IGNORED": 0,
            }
            open_stages = {"UNASSIGNED", "IN_PROGRESS", "PENDING_VERIFY"}
            overdue = 0
            auto_assigned = 0
            assignees: dict[str, dict[str, int]] = {
                name: {
                    "open": 0,
                    "in_progress": 0,
                    "pending_verify": 0,
                    "done": 0,
                    "ignored": 0,
                    "overdue": 0,
                    "total": 0,
                }
                for name in member_names
            }
            clusters: dict[str, dict[str, Any]] = {}
            for entry in entries:
                stage = entry["stage"]
                stage_counts[stage] += 1
                is_open = stage in open_stages
                is_overdue = bool(is_open and entry["due_at"] < ref_now)
                if is_overdue:
                    overdue += 1
                if entry["auto_assigned"]:
                    auto_assigned += 1
                assignee = entry["assignee"]
                if assignee is not None:
                    bucket = assignees[assignee]
                    bucket["total"] += 1
                    if is_open:
                        bucket["open"] += 1
                    if stage == "IN_PROGRESS":
                        bucket["in_progress"] += 1
                    elif stage == "PENDING_VERIFY":
                        bucket["pending_verify"] += 1
                    elif stage == "DONE":
                        bucket["done"] += 1
                    elif stage == "IGNORED":
                        bucket["ignored"] += 1
                    if is_overdue:
                        bucket["overdue"] += 1
                key = f"{entry['issue_type']}|{entry['tag'] or ''}"
                cluster = clusters.setdefault(
                    key,
                    {
                        "issue_type": entry["issue_type"],
                        "tag": entry["tag"],
                        "total": 0,
                        "open": 0,
                        "closed": 0,
                        "unassigned": 0,
                        "overdue": 0,
                        "owners": set(),
                    },
                )
                cluster["total"] += 1
                if is_open:
                    cluster["open"] += 1
                else:
                    cluster["closed"] += 1
                if is_open and not assignee:
                    cluster["unassigned"] += 1
                if is_overdue:
                    cluster["overdue"] += 1
                if assignee:
                    cluster["owners"].add(assignee)
            closed = stage_counts["DONE"] + stage_counts["IGNORED"]
            total_count = len(entries)
            return {
                "total": total_count,
                "counts": stage_counts,
                "closed": closed,
                "closure_rate": closed / total_count if total_count else 0.0,
                "overdue": overdue,
                "auto_assigned": auto_assigned,
                "unassigned": stage_counts["UNASSIGNED"],
                "assignees": assignees,
                "clusters": clusters,
            }

        listener_attached = False
        statements: list[str] = []

        def _before(
            _conn: Any,
            _cursor: Any,
            statement: str,
            _parameters: Any,
            _context: Any,
            _executemany: Any,
        ) -> None:
            statements.append(" ".join(str(statement).split()))

        async with open_bypass_session() as db:
            task = await db.get(BatchTask, task_id)
            assert task is not None

            # --- triage_items(page=2, page_size=10) 只读：SQL LIMIT/OFFSET 下推 ---
            event.listen(engine.sync_engine, "before_cursor_execute", _before)
            listener_attached = True
            try:
                items, total = await triage_service.triage_items(
                    db,
                    task,
                    allow_write=False,
                    scope="actionable",
                    page=2,
                    page_size=10,
                )
            finally:
                event.remove(engine.sync_engine, "before_cursor_execute", _before)
                listener_attached = False
            assert total == n == 132
            assert len(items) == 10
            page_sql = [
                sql
                for sql in statements
                if "from execution_record" in sql.lower()
                and "limit" in sql.lower()
            ]
            assert page_sql, statements
            assert any("offset" in sql.lower() for sql in page_sql)
            assert any("order by" in sql.lower() for sql in page_sql)
            assert any(
                "count(" in sql.lower() and "from execution_record" in sql.lower()
                for sql in statements
            ), "total COUNT 必须下推 SQL"
            assert not any(
                re.search(r"(?i)\bselect\s+execution_record\.id\b", sql)
                and "from execution_record" in sql.lower()
                and "limit" not in sql.lower()
                for sql in statements
            ), f"triage_items 不得全量加载 ExecutionRecord: {statements}"
            assert not any(
                sql.strip().lower().startswith(("insert ", "update ", "delete "))
                for sql in statements
            ), "allow_write=False 不得发出任何写 SQL"

            # 允许写入路径（数据已物化）应返回同一页与同一总数。
            admin_items, admin_total = await triage_service.triage_items(
                db, task, allow_write=True, scope="actionable", page=2, page_size=10
            )
            assert admin_total == total
            assert [int(item.execution.id) for item in admin_items] == [
                int(item.execution.id) for item in items
            ]
            beyond, beyond_total = await triage_service.triage_items(
                db, task, allow_write=False, page=99, page_size=10
            )
            assert beyond_total == total and beyond == []

            # 特殊字符 keyword（% / _ / 反斜杠）按字面 LIKE 匹配，不能变全表通配。
            keyword_items, keyword_total = await triage_service.triage_items(
                db,
                task,
                allow_write=False,
                keyword="100%_done\\path",
                page_size=50,
            )
            assert keyword_total == 3
            expected_keyword_codes = {
                f"COV-TRIAGE-CASE-{marker}-{i:03d}" for i in (10, 11, 12)
            }
            assert {item.execution.case_code for item in keyword_items} == expected_keyword_codes
            assert all("100%_done\\path" not in (item.execution.case_name or "") for item in keyword_items)
            # 通配字符必须按字面转义：单独 % / \ 只能命中含该字面量的 3 条记录；
            # 单独的 _ 也只能命中字面含下划线的记录（含 ghost_owner 与 3 条特殊消息），
            # 若未转义会退化为全表匹配（132 条）。
            for wildcard in ("%", "\\"):
                lit_items, lit_total = await triage_service.triage_items(
                    db, task, allow_write=False, keyword=wildcard, page_size=50
                )
                assert lit_total == 3, (wildcard, lit_total)
                assert {item.execution.case_code for item in lit_items} == expected_keyword_codes
            underscore_codes = expected_keyword_codes | {
                f"COV-TRIAGE-CASE-{marker}-{spec['index']:03d}"
                for spec in specs
                if spec["owner"] == "ghost_owner"
            }
            assert len(underscore_codes) == 25
            under_items, under_total = await triage_service.triage_items(
                db, task, allow_write=False, keyword="_", page_size=50
            )
            assert under_total == 25 < n
            assert {item.execution.case_code for item in under_items} == underscore_codes
            decoy_items, decoy_total = await triage_service.triage_items(
                db, task, allow_write=False, keyword="100Xdone path", page_size=50
            )
            assert decoy_total == 1
            assert [item.execution.case_code for item in decoy_items] == [
                f"COV-TRIAGE-CASE-{marker}-013"
            ]
            missing_items, missing_total = await triage_service.triage_items(
                db, task, allow_write=False, keyword="100%_X\\missing", page_size=50
            )
            assert missing_total == 0 and missing_items == []

            # 时间窗下推：精确匹配 expected，窗口外项被排除。
            since = base - timedelta(days=2, hours=1)
            until = base + timedelta(minutes=1)
            expected_window = [
                entry
                for entry in expected_entries
                if since <= entry["finished_at"] <= until
            ]
            assert 0 < len(expected_window) < n
            window_items, window_total = await triage_service.triage_items(
                db,
                task,
                allow_write=False,
                since=since,
                until=until,
                page_size=200,
            )
            assert window_total == len(expected_window)
            assert {int(item.execution.id) for item in window_items} == {
                entry["execution_id"] for entry in expected_window
            }
            future_items, future_total = await triage_service.triage_items(
                db,
                task,
                allow_write=False,
                since=datetime.now() + timedelta(days=1),
                page_size=50,
            )
            assert future_total == 0 and future_items == []

            # 多环境 / environment_id=0 UNBOUND 过滤
            for env_scope, expected_count in (
                (env_a_id, sum(1 for e in expected_entries if e["env_id"] == env_a_id)),
                (env_b_id, sum(1 for e in expected_entries if e["env_id"] == env_b_id)),
                (0, sum(1 for e in expected_entries if e["env_id"] is None)),
            ):
                assert expected_count == 44
                env_items, env_total = await triage_service.triage_items(
                    db,
                    task,
                    allow_write=False,
                    environment_id=env_scope,
                    page_size=200,
                )
                assert env_total == expected_count
                assert {int(item.execution.id) for item in env_items} == {
                    e["execution_id"]
                    for e in expected_entries
                    if (e["env_id"] is None if env_scope == 0 else e["env_id"] == env_scope)
                }
            nonexistent_items, nonexistent_total = await triage_service.triage_items(
                db, task, allow_write=False, environment_id=2_000_000_000, page_size=10
            )
            assert nonexistent_total == 0 and nonexistent_items == []

            # --- summary / assignees / clusters 全部 SQL 聚合精确一致 ---
            agg_statements: list[str] = []

            def _capture_agg(
                _conn: Any,
                _cursor: Any,
                statement: str,
                _parameters: Any,
                _context: Any,
                _executemany: Any,
            ) -> None:
                agg_statements.append(" ".join(str(statement).split()))

            event.listen(engine.sync_engine, "before_cursor_execute", _capture_agg)
            listener_attached = True
            try:
                summary = await triage_service.triage_summary(
                    db, task, allow_write=False
                )
                assignees = await triage_service.triage_assignees(
                    db, task, allow_write=False
                )
                clusters = await triage_service.triage_clusters(
                    db, task, allow_write=False
                )
            finally:
                event.remove(engine.sync_engine, "before_cursor_execute", _capture_agg)
                listener_attached = False
            # 使用查询时刻重新计算 overdue，避免统计瞬间漂移。
            expected_now = _expected_snapshot(expected_entries, datetime.now())
            assert summary.total == expected_now["total"] == 132
            assert summary.counts.model_dump() == {
                key.lower(): value
                for key, value in expected_now["counts"].items()
            }
            assert summary.closed == expected_now["closed"]
            assert summary.closure_rate == pytest.approx(expected_now["closure_rate"])
            assert summary.overdue == expected_now["overdue"]
            assert summary.auto_assigned == expected_now["auto_assigned"]
            assert summary.unassigned == expected_now["unassigned"]

            assignee_map = {row.username: row for row in assignees}
            assert set(assignee_map) == member_names
            for username in member_names:
                row = assignee_map[username]
                bucket = expected_now["assignees"][username]
                for field, value in bucket.items():
                    assert getattr(row, field) == value, (username, field)
                assert row.available is True
            assert all(row.available is False for row in assignees if row.username not in member_names)

            cluster_map = {cluster.key: cluster for cluster in clusters}
            assert set(cluster_map) == set(expected_now["clusters"])
            for key, expected_cluster in expected_now["clusters"].items():
                actual = cluster_map[key]
                assert actual.issue_type == expected_cluster["issue_type"]
                assert actual.tag == expected_cluster["tag"]
                assert actual.total == expected_cluster["total"]
                assert actual.open == expected_cluster["open"]
                assert actual.closed == expected_cluster["closed"]
                assert actual.unassigned == expected_cluster["unassigned"]
                assert actual.overdue == expected_cluster["overdue"]
                assert actual.owners == sorted(expected_cluster["owners"])
            grouped_sql = [
                sql for sql in agg_statements if "group by" in sql.lower()
            ]
            assert len(grouped_sql) >= 3, agg_statements
            assert not any(
                re.search(r"(?i)\bselect\s+execution_record\.id\b", sql)
                and "from execution_record" in sql.lower()
                and "limit" not in sql.lower()
                for sql in agg_statements
            ), agg_statements
    finally:
        if listener_attached:
            with contextlib.suppress(Exception):
                event.remove(engine.sync_engine, "before_cursor_execute", _before)
        await _cleanup_task_tree(task_id, case_ids, env_ids=env_ids)


@pytest.mark.asyncio
async def test_triage_balance_load_counts_multi_environment_unclosed_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _require_db()
    project = await _project_info()
    marker = uuid.uuid4().hex[:8]
    base = datetime.now() - timedelta(hours=4)
    case_ids: list[int] = []
    env_ids: list[int] = []
    heavy_user_id: int | None = None
    task_id: int | None = None
    heavy_username = f"cov_heavy_{marker}"
    try:
        async with open_bypass_session() as db:
            role = (
                await db.execute(select(SysRole).where(SysRole.code == "PROJECT_OWNER"))
            ).scalar_one()
            user = SysUser(
                username=heavy_username,
                username_lower=heavy_username.lower(),
                display_name=heavy_username,
                password_hash=hash_password("Str0ng-Passw0rd!"),
                status="ACTIVE",
                must_change_password=False,
                token_version=1,
            )
            db.add(user)
            await db.flush()
            heavy_user_id = int(user.id)
            db.add(
                ProjectMember(
                    project_id=project["id"],
                    user_id=heavy_user_id,
                    role_id=role.id,
                )
            )
            env_a = Environment(
                project_id=project["id"],
                code=f"COV-BAL-A-{marker}",
                name=f"balance env A {marker}",
                base_url="http://127.0.0.1:8004",
            )
            env_b = Environment(
                project_id=project["id"],
                code=f"COV-BAL-B-{marker}",
                name=f"balance env B {marker}",
                base_url="http://127.0.0.1:8005",
            )
            db.add_all([env_a, env_b])
            await db.flush()
            env_a_id, env_b_id = int(env_a.id), int(env_b.id)
            env_ids = [env_a_id, env_b_id]

            # 6 个跨环境用例（每个 case 在 envA / envB / UNBOUND 各有最新失败）
            # + 8 个 admin 单环境在办用例 + 1 个待分派 target 用例。
            cross_cases = 6
            admin_cases = 8
            total_unique = cross_cases + admin_cases + 1
            case_rows = [
                TestCase(
                    project_id=project["id"],
                    code=f"COV-BAL-CASE-{marker}-{i:02d}",
                    name=f"balance case {i} {marker}",
                    case_type="SINGLE",
                    status="ACTIVE",
                    priority="P1",
                    tags=["balance"],
                    current_version=1,
                    dedupe_hash=f"cov-balance-{marker}-{i:02d}",
                    expected_answer="ok",
                )
                for i in range(total_unique)
            ]
            db.add_all(case_rows)
            await db.flush()
            case_ids = [int(row.id) for row in case_rows]
            task = BatchTask(
                project_id=project["id"],
                code=f"COV-BAL-TASK-{marker}",
                name=f"balance task {marker}",
                status="COMPLETED",
                control_state="FINISHED",
                case_ids=case_ids,
                total_cases=total_unique,
                finished_cases=total_unique,
                fail_count=total_unique,
                concurrency=1,
                qps_limit=5.0,
                schedule_type="IMMEDIATE",
                schedule_active=False,
                created_by="admin",
                started_at=base - timedelta(hours=1),
                finished_at=base,
            )
            db.add(task)
            await db.flush()
            task_id = int(task.id)

            executions: list[ExecutionRecord] = []
            cross_execs: list[int] = []
            admin_execs: list[int] = []
            target_exec_id = 0
            for i in range(cross_cases):
                for offset, env_id in enumerate((env_a_id, env_b_id, None)):
                    exec_row = ExecutionRecord(
                        project_id=project["id"],
                        project_stage=project["stage"],
                        trace_uid=f"trace-bal-{marker}-cross-{i}-{offset}",
                        task_id=task_id,
                        case_id=case_ids[i],
                        case_version=1,
                        environment_id=env_id,
                        source="BATCH",
                        status="FAIL",
                        pass_flag=False,
                        total_score=40.0,
                        error_kind="ENV",
                        error_message=f"cross env failure {i}-{offset}",
                        started_at=base - timedelta(hours=3, minutes=i * 3 + offset),
                        finished_at=base - timedelta(hours=2, minutes=i * 3 + offset),
                    )
                    executions.append(exec_row)
            for i in range(admin_cases):
                exec_row = ExecutionRecord(
                    project_id=project["id"],
                    project_stage=project["stage"],
                    trace_uid=f"trace-bal-{marker}-admin-{i}",
                    task_id=task_id,
                    case_id=case_ids[cross_cases + i],
                    case_version=1,
                    environment_id=None,
                    source="BATCH",
                    status="FAIL",
                    pass_flag=False,
                    total_score=40.0,
                    error_kind="BUSINESS",
                    error_message=f"admin open failure {i}",
                    started_at=base - timedelta(hours=1, minutes=i),
                    finished_at=base - timedelta(minutes=i + 1),
                )
                executions.append(exec_row)
            target_row = ExecutionRecord(
                project_id=project["id"],
                project_stage=project["stage"],
                trace_uid=f"trace-bal-{marker}-target",
                task_id=task_id,
                case_id=case_ids[cross_cases + admin_cases],
                case_version=1,
                environment_id=None,
                source="BATCH",
                status="FAIL",
                pass_flag=False,
                total_score=40.0,
                error_kind="BUSINESS",
                error_message="target unassigned failure",
                started_at=base - timedelta(minutes=10),
                finished_at=base - timedelta(minutes=5),
            )
            executions.append(target_row)
            db.add_all(executions)
            await db.flush()
            for i in range(cross_cases):
                for row in executions[i * 3 : i * 3 + 3]:
                    cross_execs.append(int(row.id))
            admin_execs = [
                int(row.id)
                for row in executions[cross_cases * 3 : cross_cases * 3 + admin_cases]
            ]
            target_exec_id = int(executions[-1].id)
            await db.commit()

        async def _only_admin_and_heavy(_db: Any, _project_id: int) -> dict[str, dict]:
            return _fake_members(("admin", heavy_username))

        monkeypatch.setattr(triage_service, "_active_members", _only_admin_and_heavy)

        async with open_bypass_session() as db:
            task = await db.get(BatchTask, task_id)
            assert task is not None
            # 分别为 envA / envB / UNBOUND 作用域物化最新失败行。
            for scope_env in (env_a_id, env_b_id, 0):
                await triage_service.triage_items(
                    db,
                    task,
                    allow_write=True,
                    environment_id=scope_env,
                    page_size=100,
                )
            cross_triage_rows = (
                await db.execute(
                    select(CaseTriage.execution_id).where(
                        CaseTriage.task_id == task_id,
                        CaseTriage.execution_id.in_(cross_execs),
                    )
                )
            ).scalars().all()
            assert len(cross_triage_rows) == cross_cases * 3 == 18
            admin_triage_rows = (
                await db.execute(
                    select(CaseTriage.execution_id).where(
                        CaseTriage.task_id == task_id,
                        CaseTriage.execution_id.in_(admin_execs),
                    )
                )
            ).scalars().all()
            assert len(admin_triage_rows) == admin_cases == 8
            await db.execute(
                update(CaseTriage)
                .where(CaseTriage.execution_id.in_(cross_execs))
                .values(stage="IN_PROGRESS", assignee=heavy_username)
            )
            await db.execute(
                update(CaseTriage)
                .where(CaseTriage.execution_id.in_(admin_execs))
                .values(stage="IN_PROGRESS", assignee="admin")
            )
            await db.execute(
                update(CaseTriage)
                .where(CaseTriage.execution_id == target_exec_id)
                .values(stage="UNASSIGNED", assignee=None)
            )
            await db.commit()

            # 完整作用域口径：heavy 有 18 个未关闭项，admin 有 8 个。
            scope_sub = triage_service._latest_scope_triage_subquery(task_id)
            heavy_scope_count = int(
                await db.scalar(
                    select(func.count())
                    .select_from(CaseTriage)
                    .where(
                        CaseTriage.task_id == task_id,
                        CaseTriage.stage.in_(triage_service.OPEN_STAGES),
                        CaseTriage.assignee == heavy_username,
                        CaseTriage.execution_id.in_(scope_sub),
                    )
                )
                or 0
            )
            admin_scope_count = int(
                await db.scalar(
                    select(func.count())
                    .select_from(CaseTriage)
                    .where(
                        CaseTriage.task_id == task_id,
                        CaseTriage.stage.in_(triage_service.OPEN_STAGES),
                        CaseTriage.assignee == "admin",
                        CaseTriage.execution_id.in_(scope_sub),
                    )
                )
                or 0
            )
            assert heavy_scope_count == 18
            assert admin_scope_count == 8
            # 若错误地按全局每用例最新执行统计，heavy 只有 6 项（< admin 8），
            # 会错误地继续压给 heavy；完整口径应选择负载更低的 admin。
            global_sub = triage_service._latest_exec_subquery(task_id)
            heavy_global_count = int(
                await db.scalar(
                    select(func.count())
                    .select_from(CaseTriage)
                    .where(
                        CaseTriage.task_id == task_id,
                        CaseTriage.stage.in_(triage_service.OPEN_STAGES),
                        CaseTriage.assignee == heavy_username,
                        CaseTriage.execution_id.in_(global_sub),
                    )
                )
                or 0
            )
            assert heavy_global_count == 6

            user_ctx = CurrentUser(
                id=heavy_user_id,
                username=heavy_username,
                display_name=heavy_username,
                roles=frozenset({"PROJECT_OWNER"}),
                permissions=frozenset({"task:triage", "execution:annotate"}),
                is_admin=False,
                project_id=project["id"],
                project_stage=project["stage"],
            )
            bulk = await triage_service.bulk_triage(
                db,
                task,
                TriageBulkIn(
                    execution_ids=[target_exec_id],
                    action="assign",
                    strategy="BALANCE",
                ),
                user_ctx,
            )
            assert bulk.updated == 1 and bulk.skipped == 0
            target_triage = (
                await db.execute(
                    select(CaseTriage).where(CaseTriage.execution_id == target_exec_id)
                )
            ).scalar_one()
            assert target_triage.assignee == "admin", (
                "BALANCE 必须完整计入多环境未关闭项（heavy=18 > admin=8），而不是按全局最新误选 heavy"
            )
            assert target_triage.stage == "IN_PROGRESS"
            assert target_triage.assign_source == "BALANCE"
    finally:
        await _cleanup_task_tree(
            task_id,
            case_ids,
            env_ids=env_ids,
            user_ids=[heavy_user_id] if heavy_user_id else None,
        )


# --------------------------------------------------------------------------- #
# 3. MCP 42 工具契约 + 确认矩阵 + manage_case_flow
# --------------------------------------------------------------------------- #
def _visible_tools(scopes: set[str], *, scope_type: str = "USER") -> set[str]:
    tools = [SimpleNamespace(name=name) for name in ALL_TOOL_NAMES]
    scope_token = mcp_scopes_var.set(frozenset(scopes))
    type_token = mcp_token_scope_type_var.set(scope_type)
    try:
        return {str(tool.name) for tool in filter_tools_for_token(tools)}
    finally:
        mcp_token_scope_type_var.reset(type_token)
        mcp_scopes_var.reset(scope_token)


MCP_HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
    "MCP-Protocol-Version": "2025-06-18",
}

RECOMMENDED_READ_SCOPES = [
    "notification:read",
    "dashboard:read",
    "stats:read",
    "task:read",
    "execution:read",
    "case:read",
]


async def _mcp_rpc(
    client: httpx.AsyncClient,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    headers: dict[str, str],
    request_id: int = 1,
) -> dict[str, Any]:
    response = await client.post(
        "/mcp",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
            "params": params or {},
        },
        timeout=120,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert "error" not in body, body
    return body["result"]


def _resource_payload(result: dict[str, Any]) -> dict[str, Any]:
    contents = result.get("contents") or []
    assert contents, result
    text = contents[0]["text"]
    return json.loads(text)


async def test_mcp_recommended_readonly_scopes_tools_resources_and_calls_aligned() -> None:
    await _require_db()
    sfx = uuid.uuid4().hex[:8]
    project_id = int(
        await _project_id_by_code("ask-bill-dev")
    )
    username = f"cov_mcp_ro_{sfx}"
    user_id: int | None = None
    token_ids: list[int] = []
    case_id: int | None = None
    task_id: int | None = None
    execution_id: int | None = None
    try:
        async with open_bypass_session() as db:
            dev = (
                await db.execute(select(Project).where(Project.id == project_id))
            ).scalar_one()
            user = await _make_user(
                db,
                username,
                project_memberships=(("ask-bill-dev", "PROJECT_RUNNER"),),
            )
            user_id = int(user.id)
            case = TestCase(
                project_id=project_id,
                code=f"COV-MCP-CASE-{sfx}",
                name=f"MCP 只读契约用例 {sfx}",
                case_type="SINGLE",
                status="ACTIVE",
                priority="P1",
                query="q",
                expected_answer="a",
                current_version=1,
                dedupe_hash=f"cov-mcp-{sfx}",
            )
            db.add(case)
            await db.flush()
            case_id = int(case.id)
            task = BatchTask(
                project_id=project_id,
                code=f"COV-MCP-TASK-{sfx}",
                name=f"MCP 只读契约任务 {sfx}",
                status="COMPLETED",
                control_state="FINISHED",
                case_ids=[case_id],
                total_cases=1,
                finished_cases=1,
                fail_count=0,
                concurrency=1,
                created_by="admin",
                started_at=datetime.now() - timedelta(minutes=2),
                finished_at=datetime.now() - timedelta(minutes=1),
            )
            db.add(task)
            await db.flush()
            task_id = int(task.id)
            execution = ExecutionRecord(
                project_id=project_id,
                project_stage=str(dev.stage or "DEV"),
                trace_uid=f"trace-cov-mcp-{sfx}",
                task_id=task_id,
                case_id=case_id,
                case_version=1,
                source="BATCH",
                status="PASS",
                pass_flag=True,
                total_score=100.0,
                turns_used=1,
                started_at=datetime.now() - timedelta(seconds=20),
                finished_at=datetime.now() - timedelta(seconds=10),
            )
            db.add(execution)
            await db.flush()
            execution_id = int(execution.id)
            await db.commit()

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=BASE) as api:
            _, login_headers = await _login(api, username)
            # 1) 文档推荐只读 scopes
            minted = await api.post(
                "/auth/tokens",
                headers=login_headers,
                json={
                    "name": f"cov-mcp-ro-{sfx}",
                    "scopes": RECOMMENDED_READ_SCOPES,
                    "scope_type": "USER",
                    "allowed_project_ids": [project_id],
                    "expires_in_days": 1,
                },
            )
            assert minted.status_code == 201, minted.text
            token_ids.append(int(minted.json()["id"]))
            raw_token = minted.json()["token"]
            # 2) 缺少 stats:read 的对照令牌
            minted_no_stats = await api.post(
                "/auth/tokens",
                headers=login_headers,
                json={
                    "name": f"cov-mcp-no-stats-{sfx}",
                    "scopes": [
                        scope
                        for scope in RECOMMENDED_READ_SCOPES
                        if scope != "stats:read"
                    ],
                    "scope_type": "USER",
                    "allowed_project_ids": [project_id],
                    "expires_in_days": 1,
                },
            )
            assert minted_no_stats.status_code == 201, minted_no_stats.text
            token_ids.append(int(minted_no_stats.json()["id"]))
            raw_no_stats = minted_no_stats.json()["token"]

        headers = {
            **MCP_HEADERS,
            "Authorization": f"Bearer {raw_token}",
            "X-Project-Id": str(project_id),
        }
        no_stats_headers = {
            **MCP_HEADERS,
            "Authorization": f"Bearer {raw_no_stats}",
            "X-Project-Id": str(project_id),
        }
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=transport, base_url="http://t", timeout=120
        ) as mcp:
            await _mcp_rpc(
                mcp,
                "initialize",
                {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "pytest-cov", "version": "1.0"},
                },
                headers=headers,
                request_id=1,
            )
            tools_result = await _mcp_rpc(mcp, "tools/list", headers=headers, request_id=2)
            listed_tools = {tool["name"] for tool in tools_result["tools"]}
            expected_visible = {
                "get_dashboard_overview",
                "compare_environments",
                "get_fact_stats",
                "get_my_context",
                "list_notifications",
                "manage_notifications",
                "search_cases",
                "get_case_detail",
                "get_case_revisions",
                "get_case_trend_and_compare",
                "list_tasks",
                "get_task_progress",
                "get_task_failures",
                "list_executions",
                "get_execution_trace",
                "get_execution_raw_excerpt",
                "get_task_failure_summary",
            }
            assert listed_tools == expected_visible
            assert listed_tools == _visible_tools(set(RECOMMENDED_READ_SCOPES))

            resources_result = await _mcp_rpc(
                mcp, "resources/list", headers=headers, request_id=3
            )
            listed_resource_uris = {
                str(item["uri"]) for item in resources_result["resources"]
            }
            assert listed_resource_uris == {
                "agent-eval://me/projects",
                "agent-eval://me/inbox",
                "agent-eval://overview/dashboard",
            }
            templates_result = await _mcp_rpc(
                mcp, "resources/templates/list", headers=headers, request_id=4
            )
            listed_template_uris = {
                str(item["uriTemplate"]) for item in templates_result["resourceTemplates"]
            }
            assert listed_template_uris == {
                "agent-eval://cases/{case_id}",
                "agent-eval://tasks/{task_id}/failure-summary",
                "agent-eval://tasks/{task_id}",
                "agent-eval://executions/{execution_id}/trace",
            }

            tool_args: dict[str, dict[str, Any]] = {
                "get_dashboard_overview": {"hours": 24, "days": 7},
                "compare_environments": {"days": 7},
                "get_fact_stats": {"limit": 5},
                "get_my_context": {},
                "list_notifications": {"limit": 5},
                "manage_notifications": {"action": "inbox", "limit": 5},
                "search_cases": {"page_size": 2},
                "get_case_detail": {"case_id": case_id},
                "get_case_revisions": {"case_id": case_id},
                "get_case_trend_and_compare": {"mode": "trend", "case_id": case_id},
                "list_tasks": {"page_size": 2},
                "get_task_progress": {"task_id": task_id},
                "get_task_failures": {
                    "task_id": task_id,
                    "include_retry_candidates": False,
                },
                "list_executions": {"page_size": 2},
                "get_execution_trace": {"execution_id": execution_id},
                "get_execution_raw_excerpt": {"execution_id": execution_id},
                "get_task_failure_summary": {"task_id": task_id},
            }
            assert set(tool_args) == expected_visible
            request_id = 10
            for name, arguments in tool_args.items():
                result = await _mcp_rpc(
                    mcp,
                    "tools/call",
                    {"name": name, "arguments": arguments},
                    headers=headers,
                    request_id=request_id,
                )
                request_id += 1
                structured = result.get("structuredContent") or {}
                if result.get("isError"):
                    error = structured.get("error") or {}
                    assert error.get("code") not in {
                        "MCP_TOOL_FORBIDDEN",
                        "MCP_SCOPE_FORBIDDEN",
                    }, (name, result)
                    assert error.get("status_code") != 403, (name, result)
                else:
                    assert structured.get("ok") is True, (name, result)
                assert "无权调用工具" not in json.dumps(result, ensure_ascii=False), name

            # 隐藏工具逐个调用必须在入口被拒（不可调用）。
            hidden_tools = set(ALL_TOOL_NAMES) - listed_tools
            assert len(hidden_tools) == 25
            for name in sorted(hidden_tools):
                result = await _mcp_rpc(
                    mcp,
                    "tools/call",
                    {"name": name, "arguments": {}},
                    headers=headers,
                    request_id=request_id,
                )
                request_id += 1
                assert result.get("isError") is True, (name, result)
                text = json.dumps(result, ensure_ascii=False)
                assert name in text and (
                    "无权调用工具" in text or "MCP_TOOL_FORBIDDEN" in text
                ), (name, result)

            # resources/read：已列出资源与模板可读，隐藏资源被 scope 拒绝。
            readable_uris = [
                ("agent-eval://me/projects", "my_projects"),
                ("agent-eval://me/inbox", "my_inbox"),
                ("agent-eval://overview/dashboard", "dashboard_overview"),
                (f"agent-eval://cases/{case_id}", "case_detail"),
                (
                    f"agent-eval://tasks/{task_id}/failure-summary",
                    "task_failure_summary",
                ),
                (f"agent-eval://tasks/{task_id}", "task_progress"),
                (
                    f"agent-eval://executions/{execution_id}/trace",
                    "execution_trace",
                ),
            ]
            for uri, label in readable_uris:
                result = await _mcp_rpc(
                    mcp,
                    "resources/read",
                    {"uri": uri},
                    headers=headers,
                    request_id=request_id,
                )
                request_id += 1
                payload = _resource_payload(result)
                assert payload.get("ok") is True, (label, payload)

            hidden_uri_requirements = {
                "agent-eval://environments": "environment:read",
                "agent-eval://models": "model:read",
                "agent-eval://prompts": "prompt:read",
                "agent-eval://calibers": "caliber:read",
                "agent-eval://capabilities": "capability:read",
            }
            for uri, missing_scope in hidden_uri_requirements.items():
                result = await _mcp_rpc(
                    mcp,
                    "resources/read",
                    {"uri": uri},
                    headers=headers,
                    request_id=request_id,
                )
                request_id += 1
                payload = _resource_payload(result)
                assert payload.get("ok") is False, (missing_scope, payload)
                error = payload.get("error") or {}
                assert error.get("status_code") == 403, (missing_scope, payload)

            # 未持 stats:read 的令牌：dashboard 工具与 Resource 同步隐藏/拒绝。
            no_stats_tools = await _mcp_rpc(
                mcp, "tools/list", headers=no_stats_headers, request_id=request_id
            )
            request_id += 1
            no_stats_names = {tool["name"] for tool in no_stats_tools["tools"]}
            assert "get_dashboard_overview" not in no_stats_names
            assert "get_fact_stats" not in no_stats_names
            assert "get_dashboard_overview" in listed_tools
            no_stats_resources = await _mcp_rpc(
                mcp, "resources/list", headers=no_stats_headers, request_id=request_id
            )
            request_id += 1
            no_stats_uris = {
                str(item["uri"]) for item in no_stats_resources["resources"]
            }
            assert "agent-eval://overview/dashboard" not in no_stats_uris
            assert "agent-eval://overview/dashboard" in listed_resource_uris
            denied_tool = await _mcp_rpc(
                mcp,
                "tools/call",
                {"name": "get_dashboard_overview", "arguments": {}},
                headers=no_stats_headers,
                request_id=request_id,
            )
            request_id += 1
            assert denied_tool.get("isError") is True
            denied_resource = await _mcp_rpc(
                mcp,
                "resources/read",
                {"uri": "agent-eval://overview/dashboard"},
                headers=no_stats_headers,
                request_id=request_id,
            )
            request_id += 1
            denied_payload = _resource_payload(denied_resource)
            assert denied_payload.get("ok") is False
            assert (denied_payload.get("error") or {}).get("status_code") == 403
    finally:
        async with open_bypass_session() as db:
            if token_ids:
                from agent_eval.models.workspace import SysApiToken

                await db.execute(
                    delete(SysApiToken).where(SysApiToken.id.in_(token_ids))
                )
            if user_id is not None:
                await db.execute(
                    delete(ProjectMember).where(ProjectMember.user_id == user_id)
                )
                await db.execute(
                    delete(sys_user_role).where(sys_user_role.c.user_id == user_id)
                )
                await db.execute(delete(SysUser).where(SysUser.id == user_id))
            await db.commit()
        await _cleanup_task_tree(task_id, [case_id] if case_id else [])


async def _project_id_by_code(code: str) -> int:
    async with open_bypass_session() as db:
        return int(
            (await db.execute(select(Project.id).where(Project.code == code))).scalar_one()
        )


@contextlib.contextmanager
def _mcp_actor(actor_id: int):
    tokens = [
        (mcp_actor_id_var, mcp_actor_id_var.set(actor_id)),
        (mcp_token_id_var, mcp_token_id_var.set(actor_id % 1000)),
        (mcp_token_scope_type_var, mcp_token_scope_type_var.set("USER")),
        (mcp_scopes_var, mcp_scopes_var.set(frozenset({"environment:write"}))),
    ]
    try:
        yield
    finally:
        for var, token in reversed(tokens):
            var.reset(token)


async def _invoke_mask_case(
    tool_name: str, client: FakeClient, action: str, kwargs: dict[str, Any]
) -> Any:
    if tool_name == "manage_environment":
        return await infra_tool.manage_environment(client, action=action, **kwargs)
    if tool_name == "manage_environment_variables_and_debug":
        return await infra_tool.environment_variables_and_debug(
            client, action=action, **kwargs
        )
    if tool_name == "manage_model":
        return await infra_tool.manage_model(client, action=action, **kwargs)
    if tool_name == "manage_telemetry_provider":
        return await infra_tool.manage_telemetry_provider(client, action=action, **kwargs)
    if tool_name == "get_execution_raw_excerpt":
        return await executions_tool.raw_excerpt(client, **kwargs)
    raise AssertionError(tool_name)


def _target_call_count(client: FakeClient, method: str, path: str) -> int:
    return sum(1 for call in client.calls if call[0] == method and call[1] == path)


def _write_call_count(client: FakeClient) -> int:
    return sum(1 for call in client.calls if call[0] in {"POST", "PUT", "PATCH", "DELETE"})


_ENV_COMMON_TAMPER = {
    "env_id": 10,
    "payload": {"name": "tampered-env"},
    "keyword": "tampered",
    "is_active": False,
    "page": 2,
    "page_size": 10,
}
_MODEL_COMMON_TAMPER = {
    "model_id": 5,
    "payload": {"name": "tampered-model"},
    "keyword": "tampered",
    "page": 2,
    "page_size": 10,
}
_TELEM_COMMON_TAMPER = {
    "provider_id": 7,
    "payload": {"name": "tampered-provider"},
    "keyword": "tampered",
    "page": 2,
    "page_size": 10,
}
_RAW_TAMPER = {
    "execution_id": 10,
    "turn_index": 2,
    "section": "request",
    "offset": 8,
    "max_bytes": 256,
}


def _env_case(
    action: str,
    kwargs: dict[str, Any],
    responses: dict[tuple[str, str], Any],
    method: str,
    path: str,
    tamper: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "id": f"manage_environment:{action}",
        "tool": "manage_environment",
        "action": action,
        "kwargs": kwargs,
        "responses": responses,
        "method": method,
        "path": path,
        "tamper": tamper if tamper is not None else _ENV_COMMON_TAMPER,
    }


def _model_case(
    action: str,
    kwargs: dict[str, Any],
    responses: dict[tuple[str, str], Any],
    method: str,
    path: str,
    tamper: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "id": f"manage_model:{action}",
        "tool": "manage_model",
        "action": action,
        "kwargs": kwargs,
        "responses": responses,
        "method": method,
        "path": path,
        "tamper": tamper if tamper is not None else _MODEL_COMMON_TAMPER,
    }


def _telem_case(
    action: str,
    kwargs: dict[str, Any],
    responses: dict[tuple[str, str], Any],
    method: str,
    path: str,
    tamper: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "id": f"manage_telemetry_provider:{action}",
        "tool": "manage_telemetry_provider",
        "action": action,
        "kwargs": kwargs,
        "responses": responses,
        "method": method,
        "path": path,
        "tamper": tamper if tamper is not None else _TELEM_COMMON_TAMPER,
    }


MASK_SECRETS_FALSE_CONFIRM_MATRIX: list[dict[str, Any]] = [
    # ---- manage_environment ----
    _env_case(
        "list",
        {
            "env_id": 9,
            "payload": {"name": "list-env"},
            "keyword": "qa",
            "is_active": True,
            "page": 1,
            "page_size": 20,
        },
        {("GET", "/environments"): {"items": [], "total": 0}},
        "GET",
        "/environments",
    ),
    _env_case(
        "get",
        {
            "env_id": 9,
            "payload": {"name": "get-env"},
            "keyword": "get-key",
            "is_active": True,
            "page": 1,
            "page_size": 20,
        },
        {("GET", "/environments/9"): {"id": 9, "code": "ENV-9"}},
        "GET",
        "/environments/9",
    ),
    _env_case(
        "create",
        {
            "env_id": 9,
            "payload": {"code": "ENV-NEW", "name": "新建环境"},
            "keyword": "new",
            "is_active": True,
            "page": 1,
            "page_size": 20,
        },
        {("POST", "/environments"): {"id": 10, "code": "ENV-NEW"}},
        "POST",
        "/environments",
    ),
    _env_case(
        "update",
        {
            "env_id": 9,
            "payload": {"name": "renamed"},
            "keyword": "upd",
            "is_active": True,
            "page": 1,
            "page_size": 20,
        },
        {("PUT", "/environments/9"): {"id": 9, "code": "ENV-9"}},
        "PUT",
        "/environments/9",
    ),
    _env_case(
        "delete",
        {"env_id": 9},
        {("GET", "/environments/9/usage"): {"case_count": 0}},
        "DELETE",
        "/environments/9",
        tamper={"env_id": 10},
    ),
    _env_case(
        "usage",
        {
            "env_id": 9,
            "payload": {"name": "usage"},
            "keyword": "usage",
            "is_active": True,
            "page": 1,
            "page_size": 20,
        },
        {("GET", "/environments/9/usage"): {"case_count": 0}},
        "GET",
        "/environments/9/usage",
    ),
    _env_case(
        "health_check",
        {
            "env_id": 9,
            "payload": {"name": "health"},
            "keyword": "health",
            "is_active": True,
            "page": 1,
            "page_size": 20,
        },
        {("POST", "/environments/9/health-check"): {"ok": True}},
        "POST",
        "/environments/9/health-check",
    ),
    _env_case(
        "impact",
        {
            "env_id": 9,
            "payload": {"name": "impact"},
            "keyword": "impact",
            "is_active": True,
            "page": 1,
            "page_size": 20,
        },
        {("GET", "/environments/9/usage"): {"case_count": 0}},
        "GET",
        "/environments/9/usage",
    ),
    _env_case(
        "fork",
        {
            "env_id": 9,
            "payload": {"code": "ENV-FORK", "name": "Fork 环境"},
            "keyword": "fork",
            "is_active": True,
            "page": 1,
            "page_size": 20,
        },
        {("POST", "/environments/clone-template"): {"id": 11, "code": "ENV-FORK"}},
        "POST",
        "/environments/clone-template",
    ),
    _env_case(
        "publish_to_domain",
        {"env_id": 9},
        {
            ("GET", "/environments/9/usage"): {"case_count": 0},
            ("PUT", "/environments/9"): {"id": 9, "code": "ENV-9"},
        },
        "PUT",
        "/environments/9",
        tamper={"env_id": 10},
    ),
    _env_case(
        "sync",
        {
            "env_id": 9,
            "payload": {"template_id": 4},
            "keyword": "sync",
            "is_active": True,
            "page": 1,
            "page_size": 20,
        },
        {("POST", "/environments/9/sync-protocol"): {"id": 9, "code": "ENV-9"}},
        "POST",
        "/environments/9/sync-protocol",
    ),
    # ---- manage_environment_variables_and_debug ----
    {
        "id": "manage_environment_variables_and_debug:list_variables",
        "tool": "manage_environment_variables_and_debug",
        "action": "list_variables",
        "kwargs": {"env_id": 9, "payload": {"variables": [{"key": "K"}]}},
        "responses": {("GET", "/environments/9/variables"): [{"key": "K"}]},
        "method": "GET",
        "path": "/environments/9/variables",
        "tamper": {"env_id": 10, "payload": {"variables": [{"key": "X"}]}},
    },
    {
        "id": "manage_environment_variables_and_debug:replace_variables",
        "tool": "manage_environment_variables_and_debug",
        "action": "replace_variables",
        "kwargs": {
            "env_id": 9,
            "payload": {"variables": [{"key": "K", "value_plain": "SECRET"}]},
        },
        "responses": {
            ("PUT", "/environments/9/variables"): [{"key": "K", "value_plain": "SECRET"}]
        },
        "method": "PUT",
        "path": "/environments/9/variables",
        "tamper": {
            "env_id": 10,
            "payload": {"variables": [{"key": "K2", "value_plain": "SECRET2"}]},
        },
    },
    {
        "id": "manage_environment_variables_and_debug:preview",
        "tool": "manage_environment_variables_and_debug",
        "action": "preview",
        "kwargs": {"env_id": 9, "payload": {"case_id": 1}},
        "responses": {("POST", "/environments/9/preview"): {"rendered": {}}},
        "method": "POST",
        "path": "/environments/9/preview",
        "tamper": {"env_id": 10, "payload": {"case_id": 2}},
    },
    {
        "id": "manage_environment_variables_and_debug:debug_chat",
        "tool": "manage_environment_variables_and_debug",
        "action": "debug_chat",
        "kwargs": {"env_id": 9, "payload": {"case_id": 1, "query": "hi"}},
        "responses": {("POST", "/environments/9/debug-chat"): {"ok": True}},
        "method": "POST",
        "path": "/environments/9/debug-chat",
        "tamper": {"env_id": 10, "payload": {"case_id": 2, "query": "bye"}},
    },
    # ---- manage_model ----
    _model_case(
        "list",
        {
            "model_id": 4,
            "payload": {"role": "JUDGE"},
            "keyword": "model",
            "page": 1,
            "page_size": 20,
        },
        {("GET", "/models"): {"items": [], "total": 0}},
        "GET",
        "/models",
    ),
    _model_case(
        "get",
        {
            "model_id": 4,
            "payload": {"name": "model"},
            "keyword": "model",
            "page": 1,
            "page_size": 20,
        },
        {("GET", "/models/4"): {"id": 4, "code": "M-4"}},
        "GET",
        "/models/4",
    ),
    _model_case(
        "create",
        {
            "model_id": 4,
            "payload": {"code": "M-NEW", "name": "新模型"},
            "keyword": "new",
            "page": 1,
            "page_size": 20,
        },
        {("POST", "/models"): {"id": 5, "code": "M-NEW"}},
        "POST",
        "/models",
    ),
    _model_case(
        "update",
        {
            "model_id": 4,
            "payload": {"name": "renamed"},
            "keyword": "upd",
            "page": 1,
            "page_size": 20,
        },
        {("PUT", "/models/4"): {"id": 4, "code": "M-4"}},
        "PUT",
        "/models/4",
    ),
    _model_case(
        "delete",
        {"model_id": 4},
        {("GET", "/models/4"): {"id": 4, "code": "M-4"}},
        "DELETE",
        "/models/4",
        tamper={"model_id": 5},
    ),
    _model_case(
        "test",
        {
            "model_id": 4,
            "payload": {"name": "test"},
            "keyword": "test",
            "page": 1,
            "page_size": 20,
        },
        {("POST", "/models/4/test"): {"ok": True}},
        "POST",
        "/models/4/test",
    ),
    _model_case(
        "opencode_catalog",
        {
            "model_id": 4,
            "payload": {"provider": "opencode"},
            "keyword": "catalog",
            "page": 1,
            "page_size": 20,
        },
        {("POST", "/models/opencode/catalog"): {"items": []}},
        "POST",
        "/models/opencode/catalog",
    ),
    # ---- manage_telemetry_provider ----
    _telem_case(
        "list_types",
        {
            "provider_id": 6,
            "payload": {"name": "list-types"},
            "keyword": "types",
            "page": 1,
            "page_size": 20,
        },
        {
            ("GET", "/telemetry-providers/provider-types"): [
                {"provider_type": "GENERIC_HTTP"}
            ]
        },
        "GET",
        "/telemetry-providers/provider-types",
    ),
    _telem_case(
        "list",
        {
            "provider_id": 6,
            "payload": {"name": "list"},
            "keyword": "telemetry",
            "page": 1,
            "page_size": 20,
        },
        {("GET", "/telemetry-providers"): {"items": [], "total": 0}},
        "GET",
        "/telemetry-providers",
    ),
    _telem_case(
        "get",
        {
            "provider_id": 6,
            "payload": {"name": "get"},
            "keyword": "telemetry",
            "page": 1,
            "page_size": 20,
        },
        {("GET", "/telemetry-providers/6"): {"id": 6, "code": "T-6"}},
        "GET",
        "/telemetry-providers/6",
    ),
    _telem_case(
        "create",
        {
            "provider_id": 6,
            "payload": {"code": "T-NEW", "name": "新底座"},
            "keyword": "new",
            "page": 1,
            "page_size": 20,
        },
        {("POST", "/telemetry-providers"): {"id": 7, "code": "T-NEW"}},
        "POST",
        "/telemetry-providers",
    ),
    _telem_case(
        "update",
        {
            "provider_id": 6,
            "payload": {"name": "renamed"},
            "keyword": "upd",
            "page": 1,
            "page_size": 20,
        },
        {("PUT", "/telemetry-providers/6"): {"id": 6, "code": "T-6"}},
        "PUT",
        "/telemetry-providers/6",
    ),
    _telem_case(
        "delete",
        {"provider_id": 6},
        {("GET", "/telemetry-providers/6"): {"id": 6, "code": "T-6"}},
        "DELETE",
        "/telemetry-providers/6",
        tamper={"provider_id": 7},
    ),
    _telem_case(
        "probe",
        {
            "provider_id": 6,
            "payload": {"path": "/health"},
            "keyword": "probe",
            "page": 1,
            "page_size": 20,
        },
        {("POST", "/telemetry-providers/6/probe"): {"ok": True}},
        "POST",
        "/telemetry-providers/6/probe",
    ),
    _telem_case(
        "impact",
        {
            "provider_id": 6,
            "payload": {"name": "impact"},
            "keyword": "impact",
            "page": 1,
            "page_size": 20,
        },
        {("GET", "/telemetry-providers/6/impact"): {"provider_id": 6}},
        "GET",
        "/telemetry-providers/6/impact",
    ),
    _telem_case(
        "fork",
        {
            "provider_id": 6,
            "payload": {"code": "T-FORK", "name": "Fork 底座"},
            "keyword": "fork",
            "page": 1,
            "page_size": 20,
        },
        {("POST", "/telemetry-providers/6/fork"): {"id": 8, "code": "T-FORK"}},
        "POST",
        "/telemetry-providers/6/fork",
    ),
    _telem_case(
        "publish_to_domain",
        {"provider_id": 6, "payload": {"name": "shared"}},
        {
            ("GET", "/telemetry-providers/6/impact"): {"provider_id": 6},
            ("POST", "/telemetry-providers/6/publish-to-domain"): {"id": 6},
        },
        "POST",
        "/telemetry-providers/6/publish-to-domain",
        tamper={"provider_id": 7, "payload": {"name": "tampered"}},
    ),
    _telem_case(
        "sync",
        {
            "provider_id": 6,
            "payload": {"name": "sync"},
            "keyword": "sync",
            "page": 1,
            "page_size": 20,
        },
        {("POST", "/telemetry-providers/6/sync-upstream"): {"id": 6}},
        "POST",
        "/telemetry-providers/6/sync-upstream",
    ),
    _telem_case(
        "deprecate",
        {"provider_id": 6, "payload": {"reason": "old"}},
        {
            ("GET", "/telemetry-providers/6/impact"): {"provider_id": 6},
            ("POST", "/telemetry-providers/6/deprecate"): {"id": 6},
        },
        "POST",
        "/telemetry-providers/6/deprecate",
        tamper={"provider_id": 7, "payload": {"reason": "tampered"}},
    ),
    # ---- get_execution_raw_excerpt ----
    {
        "id": "get_execution_raw_excerpt:default",
        "tool": "get_execution_raw_excerpt",
        "action": "raw",
        "kwargs": {
            "execution_id": 9,
            "turn_index": 1,
            "section": "both",
            "offset": 0,
            "max_bytes": 16384,
        },
        "responses": {
            ("GET", "/executions/9/raw"): {
                "turns": [
                    {
                        "turn": 1,
                        "request": {"q": "x"},
                        "response": {"a": "y"},
                    }
                ]
            }
        },
        "method": "GET",
        "path": "/executions/9/raw",
        "tamper": _RAW_TAMPER,
    },
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case_spec",
    MASK_SECRETS_FALSE_CONFIRM_MATRIX,
    ids=[item["id"] for item in MASK_SECRETS_FALSE_CONFIRM_MATRIX],
)
async def test_mask_secrets_false_confirm_matrix_single_confirm_and_tamper_rejected(
    case_spec: dict[str, Any],
) -> None:
    tool_name = case_spec["tool"]
    action = case_spec["action"]
    kwargs = dict(case_spec["kwargs"])
    method = case_spec["method"]
    path = case_spec["path"]
    tamper = case_spec["tamper"]
    actor_id = 991_000 + (abs(hash(case_spec["id"])) % 900)
    with _mcp_actor(actor_id):
        # 1) 首次调用只返回确认预览，不执行真实动作
        preview_client = FakeClient(case_spec["responses"])
        first = await _invoke_mask_case(
            tool_name,
            preview_client,
            action,
            {**kwargs, "mask_secrets": False},
        )
        assert first.ok is True, (case_spec["id"], first.error)
        assert first.data.get("confirm_required") is True, case_spec["id"]
        assert first.data.get("confirm_token"), case_spec["id"]
        preview = first.data.get("preview")
        if isinstance(preview, dict) and "mask_secrets" in preview:
            assert preview["mask_secrets"] is False
        assert _target_call_count(preview_client, method, path) == 0
        if method in {"POST", "PUT", "PATCH", "DELETE"}:
            assert _write_call_count(preview_client) == 0

        # 2) 携带同一 token + 相同参数：单次合并确认完成，绝不返回第二层确认
        confirm_client = FakeClient(case_spec["responses"])
        confirmed = await _invoke_mask_case(
            tool_name,
            confirm_client,
            action,
            {
                **kwargs,
                "mask_secrets": False,
                "confirm_token": first.data["confirm_token"],
            },
        )
        assert confirmed.ok is True, (case_spec["id"], confirmed.error, confirmed.summary)
        assert confirmed.data.get("confirm_required") is not True, case_spec["id"]
        assert _target_call_count(confirm_client, method, path) == 1, (
            case_spec["id"],
            confirm_client.calls,
        )

        # 3) 篡改任一绑定参数：票据失效，绝不执行真实动作
        assert tamper, case_spec["id"]
        for field, tampered_value in tamper.items():
            tamper_client = FakeClient(case_spec["responses"])
            tamper_preview = await _invoke_mask_case(
                tool_name,
                tamper_client,
                action,
                {**kwargs, "mask_secrets": False},
            )
            assert tamper_preview.data.get("confirm_required") is True
            token = tamper_preview.data["confirm_token"]
            tamper_client.calls.clear()
            rejected = await _invoke_mask_case(
                tool_name,
                tamper_client,
                action,
                {
                    **kwargs,
                    field: tampered_value,
                    "mask_secrets": False,
                    "confirm_token": token,
                },
            )
            assert rejected.data.get("confirm_required") is True, (
                case_spec["id"],
                field,
                rejected.summary,
            )
            assert rejected.data.get("confirm_token") != token
            assert _target_call_count(tamper_client, method, path) == 0, (
                case_spec["id"],
                field,
                tamper_client.calls,
            )
            if method in {"POST", "PUT", "PATCH", "DELETE"}:
                assert _write_call_count(tamper_client) == 0, (
                    case_spec["id"],
                    field,
                    tamper_client.calls,
                )


class _ScopeAwareCaseFlowClient(FakeClient):
    """按 PAT scopes 模拟后端权限：GET /cases 需要 case:read，ignore-upstream 需要 case:update。"""

    def __init__(self, scopes: set[str], cid: int, diff: dict[str, Any]) -> None:
        super().__init__()
        self.scopes = scopes
        self.cid = cid
        self.diff = diff
        self.responses = {
            ("GET", f"/case-flow/cases/{cid}/upstream-diff"): diff,
            ("POST", f"/case-flow/cases/{cid}/ignore-upstream"): {
                "dev_case_id": cid,
                "ignored_upstream_version": diff["upstream_version"],
            },
        }

    async def request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        timeout: float | None = None,
    ) -> Any:
        self.calls.append((method.upper(), path, {"params": params, "json": json_body}))
        if method.upper() == "GET" and path == f"/cases/{self.cid}":
            if "case:read" not in self.scopes:
                raise BackendError(403, "MCP_SCOPE_FORBIDDEN", "缺少 case:read scope")
            return {
                "id": self.cid,
                "code": "DEV-REAL-77",
                "name": "真实用例摘要",
            }
        if (
            method.upper() == "POST"
            and path.startswith("/case-flow/cases/")
            and "case:update" not in self.scopes
        ):
            raise BackendError(403, "MCP_SCOPE_FORBIDDEN", "缺少 case:update scope")
        if (method.upper(), path) in self.responses:
            return self.responses[(method.upper(), path)]
        return {"ok": True}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scopes",
    [
        frozenset({"case:update"}),
        frozenset({"case:update", "case_flow:pull"}),
        frozenset({"case:read", "case:update"}),
    ],
    ids=["case_update_only", "case_update_plus_pull", "case_read_plus_update"],
)
async def test_manage_case_flow_ignore_upstream_scope_combos_two_phase(
    scopes: frozenset[str],
) -> None:
    cid = 77
    upstream_diff = UpstreamDiff(
        dev_case_id=cid,
        dev_case_code="DEV-CASE-77",
        upstream_case_id=88,
        local_version=2,
        upstream_version=3,
        changes=[{"path": "query", "old": "a", "new": "b"}],
        total=1,
    )
    diff_payload = upstream_diff.model_dump(mode="json")
    assert "dev_case_code" in diff_payload and "case_code" not in diff_payload
    assert "dev_case_code" in UpstreamDiff.model_fields

    # 工具可见性：三种组合均可见；仅 case:read 不可见。
    scope_token = mcp_token_scope_type_var.set("USER")
    scopes_token = mcp_scopes_var.set(scopes)
    try:
        names = _visible_tools_in_context()
        assert "manage_case_flow" in names
    finally:
        mcp_scopes_var.reset(scopes_token)
        mcp_token_scope_type_var.reset(scope_token)
    assert "manage_case_flow" not in _visible_tools({"case:read"})

    client = _ScopeAwareCaseFlowClient(set(scopes), cid, diff_payload)
    with _mcp_actor(990_500 + len(scopes)):
        first = await manage_case_flow_impl(
            client, action="ignore_upstream", case_id=cid
        )
        assert first.ok is True
        assert first.data["confirm_required"] is True
        preview = first.data["preview"]
        assert preview["action"] == "ignore_upstream"
        assert preview["case_id"] == cid
        assert UpstreamDiff.model_validate(preview["upstream_diff"]) == upstream_diff
        assert preview["upstream_diff"]["dev_case_code"] == "DEV-CASE-77"
        assert preview["upstream_diff"]["total"] == 1
        if "case:read" in scopes:
            assert preview["case"]["code"] == "DEV-REAL-77"
            assert "degraded" not in preview["case"]
        else:
            assert preview["case"]["degraded"] is True
            assert preview["case"]["code"] == "DEV-CASE-77"
            assert "case:read" in preview["case"]["summary"]
            assert any(
                call[0] == "GET" and call[1] == f"/cases/{cid}"
                for call in client.calls
            )
        assert not any(
            call[0] == "POST" and call[1].endswith("/ignore-upstream")
            for call in client.calls
        )
        token = first.data["confirm_token"]

        # 篡改 case_id 不可复用票据
        tampered = await manage_case_flow_impl(
            client,
            action="ignore_upstream",
            case_id=cid + 1,
            confirm_token=token,
        )
        assert tampered.data.get("confirm_required") is True
        assert not any(
            call[0] == "POST" and call[1].endswith("/ignore-upstream")
            for call in client.calls
        )

        # 重新预览并携带正确 token 执行成功（二次确认只执行一次）
        fresh = await manage_case_flow_impl(
            client, action="ignore_upstream", case_id=cid
        )
        assert fresh.data["confirm_required"] is True
        executed = await manage_case_flow_impl(
            client,
            action="ignore_upstream",
            case_id=cid,
            confirm_token=fresh.data["confirm_token"],
        )
        assert executed.ok is True, (scopes, executed.error)
        assert executed.data.get("confirm_required") is not True
        posts = [
            call
            for call in client.calls
            if call[0] == "POST" and call[1] == f"/case-flow/cases/{cid}/ignore-upstream"
        ]
        assert len(posts) == 1


def _visible_tools_in_context() -> set[str]:
    tools = [SimpleNamespace(name=name) for name in ALL_TOOL_NAMES]
    return {str(tool.name) for tool in filter_tools_for_token(tools)}


# --------------------------------------------------------------------------- #
# 4. 环境脱敏 / Telemetry 旁路 fail-closed 闭环
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_domain_templates_cross_stage_masking_and_secret_read_permission() -> None:
    await _require_db()
    sfx = uuid.uuid4().hex[:8]
    env_ids: list[int] = []
    user_ids: list[int] = []
    try:
        async with open_bypass_session() as db:
            dev = (
                await db.execute(select(Project).where(Project.code == "ask-bill-dev"))
            ).scalar_one()
            qa = (
                await db.execute(select(Project).where(Project.code == "ask-bill-qa"))
            ).scalar_one()
            dev_id, qa_id = int(dev.id), int(qa.id)
            runner = await _make_user(
                db,
                f"cov_env_runner_{sfx}",
                project_memberships=(("ask-bill-dev", "PROJECT_RUNNER"),),
            )
            maintainer = await _make_user(
                db,
                f"cov_env_maint_{sfx}",
                project_memberships=(("ask-bill-dev", "PROJECT_MAINTAINER"),),
            )
            user_ids.extend([int(runner.id), int(maintainer.id)])

            qa_env = Environment(
                project_id=qa_id,
                code=f"COV-QA-TPL-{sfx}",
                name=f"QA 共享脱敏模板 {sfx}",
                base_url="http://127.0.0.1:65500",
                visibility="SHARED",
                api_path="/api/chat",
                headers_template={
                    "key": "biz-key",
                    "sig": "biz-sig",
                    "email": "ops@example.com",
                    "phone": "13800000000",
                    "app_secret": "QA-HEADER-APP-SECRET",
                    "api_key": "QA-HEADER-API-SECRET",
                    "Authorization": "Bearer {{QA_TOKEN}}",
                },
                body_template={
                    "key": "body-key",
                    "sig": "body-sig",
                    "email": "ops@example.com",
                    "phone": "13800000000",
                    "app_secret": "QA-BODY-APP-SECRET",
                    "api_key": "QA-BODY-API-SECRET",
                    "nested": {
                        "key": "nested-key",
                        "sig": "nested-sig",
                        "email": "nested@example.com",
                        "phone": "13900000000",
                        "app_secret": "QA-NESTED-APP-SECRET",
                        "api_key": "QA-NESTED-API-SECRET",
                    },
                },
                pre_hook={
                    "enabled": True,
                    "method": "POST",
                    "path": "/api/auth/token",
                    "headers": {
                        "key": "hook-header-key",
                        "sig": "hook-header-sig",
                        "email": "ops@example.com",
                        "phone": "13800000000",
                        "app_secret": "QA-HOOK-HEADER-APP-SECRET",
                        "api_key": "QA-HOOK-HEADER-API-SECRET",
                    },
                    "body": {
                        "key": "hook-body-key",
                        "sig": "hook-body-sig",
                        "email": "ops@example.com",
                        "phone": "13800000000",
                        "app_secret": "QA-HOOK-BODY-APP-SECRET",
                        "api_key": "QA-HOOK-BODY-API-SECRET",
                    },
                },
            )
            db.add(qa_env)
            await db.flush()
            qa_env_id = int(qa_env.id)
            env_ids.append(qa_env_id)

            dev_env = Environment(
                project_id=dev_id,
                code=f"COV-DEV-SECRET-{sfx}",
                name=f"DEV 密钥环境 {sfx}",
                base_url="http://127.0.0.1:65502",
                visibility="SHARED",
                headers_template={
                    "key": "dev-key",
                    "app_secret": "DEV-HEADER-APP-SECRET",
                    "api_key": "DEV-HEADER-API-SECRET",
                },
                body_template={
                    "key": "dev-body-key",
                    "app_secret": "DEV-BODY-APP-SECRET",
                    "api_key": "DEV-BODY-API-SECRET",
                },
            )
            dev_env.variables.append(
                EnvironmentVariable(
                    project_id=dev_id,
                    key="DEV_SECRET",
                    value_encrypted=encrypt_value("DEV-VAR-SECRET"),
                    is_secret=True,
                )
            )
            db.add(dev_env)
            await db.flush()
            dev_env_id = int(dev_env.id)
            env_ids.append(dev_env_id)
            await db.commit()

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
            _, runner_headers = await _login(client, f"cov_env_runner_{sfx}")
            _, maintainer_headers = await _login(client, f"cov_env_maint_{sfx}")
            runner_scoped = {**runner_headers, "X-Project-Id": str(dev_id)}
            maintainer_scoped = {**maintainer_headers, "X-Project-Id": str(dev_id)}

            for label, headers in (
                ("runner", runner_scoped),
                ("maintainer", maintainer_scoped),
            ):
                resp = await client.get("/environments/domain-templates", headers=headers)
                assert resp.status_code == 200, (label, resp.text)
                rows = {int(row["id"]): row for row in resp.json()}
                assert qa_env_id in rows
                template = rows[qa_env_id]
                headers_tpl = template["headers_template"]
                for key, expected_value in (
                    ("key", "biz-key"),
                    ("sig", "biz-sig"),
                    ("email", "ops@example.com"),
                    ("phone", "13800000000"),
                    ("Authorization", "***"),
                ):
                    assert headers_tpl[key] == expected_value, (label, key)
                assert headers_tpl["app_secret"] == "***"
                assert headers_tpl["api_key"] == "***"
                body_tpl = template["body_template"]
                for key, expected_value in (
                    ("key", "body-key"),
                    ("sig", "body-sig"),
                    ("email", "ops@example.com"),
                    ("phone", "13800000000"),
                ):
                    assert body_tpl[key] == expected_value, (label, key)
                assert body_tpl["app_secret"] == "***"
                assert body_tpl["api_key"] == "***"
                nested = body_tpl["nested"]
                assert nested["key"] == "nested-key"
                assert nested["sig"] == "nested-sig"
                assert nested["email"] == "nested@example.com"
                assert nested["phone"] == "13900000000"
                assert nested["app_secret"] == "***"
                assert nested["api_key"] == "***"
                for group, prefix in (("headers", "header"), ("body", "body")):
                    hook = template["pre_hook"][group]
                    assert hook["key"] == f"hook-{prefix}-key"
                    assert hook["sig"] == f"hook-{prefix}-sig"
                    assert hook["email"] == "ops@example.com"
                    assert hook["phone"] == "13800000000"
                    assert hook["app_secret"] == "***"
                    assert hook["api_key"] == "***"
                raw_text = json.dumps(template, ensure_ascii=False)
                for secret in (
                    "QA-HEADER-APP-SECRET",
                    "QA-HEADER-API-SECRET",
                    "QA-BODY-APP-SECRET",
                    "QA-BODY-API-SECRET",
                    "QA-NESTED-APP-SECRET",
                    "QA-NESTED-API-SECRET",
                    "QA-HOOK-HEADER-APP-SECRET",
                    "QA-HOOK-HEADER-API-SECRET",
                    "QA-HOOK-BODY-APP-SECRET",
                    "QA-HOOK-BODY-API-SECRET",
                ):
                    assert secret not in raw_text, (label, secret)
                # 跨阶段 RLS：即使持有 environment:secret_read 也不能从 DEV 直读 QA 环境
                direct_qa = await client.get(
                    f"/environments/{qa_env_id}", headers=headers
                )
                assert direct_qa.status_code == 404, (label, direct_qa.text)

            # 本阶段环境：缺少 environment:secret_read 的 RUNNER 只能看到 ***，
            # 具备 environment:secret_read 的 MAINTAINER 才能回显明文（正反向权限闭环）。
            runner_env = await client.get(
                f"/environments/{dev_env_id}", headers=runner_scoped
            )
            assert runner_env.status_code == 200, runner_env.text
            runner_body = runner_env.json()
            assert runner_body["headers_template"]["app_secret"] == "***"
            assert runner_body["headers_template"]["api_key"] == "***"
            assert runner_body["body_template"]["app_secret"] == "***"
            assert runner_body["body_template"]["api_key"] == "***"
            assert runner_body["variables"][0]["value_plain"] is None
            assert "DEV-HEADER-APP-SECRET" not in runner_env.text
            assert "DEV-VAR-SECRET" not in runner_env.text

            maintainer_env = await client.get(
                f"/environments/{dev_env_id}", headers=maintainer_scoped
            )
            assert maintainer_env.status_code == 200, maintainer_env.text
            maintainer_body = maintainer_env.json()
            assert maintainer_body["headers_template"]["app_secret"] == "DEV-HEADER-APP-SECRET"
            assert maintainer_body["body_template"]["app_secret"] == "DEV-BODY-APP-SECRET"
            assert maintainer_body["variables"][0]["value_plain"] == "DEV-VAR-SECRET"
    finally:
        async with open_bypass_session() as db:
            if env_ids:
                await db.execute(
                    delete(EnvironmentVariable).where(
                        EnvironmentVariable.environment_id.in_(env_ids)
                    )
                )
                await db.execute(delete(Environment).where(Environment.id.in_(env_ids)))
            if user_ids:
                await db.execute(
                    delete(ProjectMember).where(ProjectMember.user_id.in_(user_ids))
                )
                await db.execute(
                    delete(sys_user_role).where(sys_user_role.c.user_id.in_(user_ids))
                )
                await db.execute(delete(SysUser).where(SysUser.id.in_(user_ids)))
            await db.commit()


async def _setup_execution_with_secrets(
    *,
    project: dict[str, Any],
    marker: str,
    sidecar_mode: str,
    telemetry_status: str = "PENDING",
    attempts: int = 0,
    initial_status: str = "RUNNING",
) -> dict[str, Any]:
    case_id: int | None = None
    execution_id: int | None = None
    async with open_bypass_session() as db:
        case = TestCase(
            project_id=project["id"],
            code=f"COV-SECRET-CASE-{marker}",
            name=f"COV secret case {marker}",
            case_type="SINGLE",
            status="ACTIVE",
            priority="P1",
            current_version=1,
            dedupe_hash=f"cov-secret-{marker}",
            expected_answer="ok",
        )
        db.add(case)
        await db.flush()
        case_id = int(case.id)
        record = ExecutionRecord(
            project_id=project["id"],
            project_stage=project["stage"],
            trace_uid=str(uuid.uuid4()),
            task_id=None,
            case_id=case_id,
            case_version=1,
            source="BATCH",
            status=initial_status,
            pass_flag=(
                True if initial_status == "PASS" else (False if initial_status == "FAIL" else None)
            ),
            total_score=100.0 if initial_status == "PASS" else None,
            attempt_no=1,
            telemetry_status=telemetry_status,
            telemetry_attempts=attempts,
            started_at=now(),
            finished_at=now(),
        )
        db.add(record)
        await db.flush()
        execution_id = int(record.id)
        await db.commit()

    with project_context(
        project["id"], project["stage"], False, domain_id=project["domain_id"]
    ):
        ref_info = await trace_store.write_turn_payload(
            project_id=project["id"],
            execution_id=execution_id,
            task_id=None,
            turn_index=0,
            payload={
                "query": "q",
                "final_answer": "a",
                "input_source": "STATIC",
                "turns": {"0": {"final_answer": "a"}},
            },
        )
        ref = ref_info.ref
        if sidecar_mode == "corrupt":
            await trace_store.write_execution_secrets(
                project_id=project["id"], ref=ref, values={"CORRUPT-RUNTIME-SECRET"}
            )
            secrets_path = trace_store._secrets_path(ref, project["id"])
            secrets_path.write_text("enc:v1:corrupt-sidecar-final", encoding="utf-8")
        else:  # rotation
            settings.secret_key = f"cov-old-{uuid.uuid4().hex}"
            crypto_module._reload_fernets()
            await trace_store.write_execution_secrets(
                project_id=project["id"], ref=ref, values={"ROTATED-RUNTIME-SECRET"}
            )
            settings.secret_key = f"cov-new-{uuid.uuid4().hex}"
            crypto_module._reload_fernets()
        async with open_bypass_session() as db:
            row = await db.get(ExecutionRecord, execution_id)
            assert row is not None
            row.trace_blob_ref = ref
            await db.commit()
    return {
        "case_id": case_id,
        "execution_id": execution_id,
        "ref": ref,
        "secrets_path": trace_store._secrets_path(
            ref, project["id"]
        ),
    }


async def _cleanup_execution(execution_id: int, case_id: int) -> None:
    async with open_bypass_session() as db:
        await db.execute(delete(FactResult).where(FactResult.execution_id == execution_id))
        await db.execute(delete(JudgeResult).where(JudgeResult.execution_id == execution_id))
        await db.execute(
            delete(ExecutionRecord).where(ExecutionRecord.id == execution_id)
        )
        await db.execute(delete(TestCase).where(TestCase.id == case_id))
        await db.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("terminal_status", "sidecar_mode"),
    [
        ("PASS", "corrupt"),
        ("PASS", "rotation"),
        ("FAIL", "corrupt"),
        ("FAIL", "rotation"),
    ],
)
async def test_executor_finalize_terminal_not_overwritten_with_corrupt_or_rotated_sidecar(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
    terminal_status: str,
    sidecar_mode: str,
) -> None:
    await _require_db()
    monkeypatch.setattr(settings, "trace_storage_dir", str(tmp_path))
    project = await _project_info()
    marker = uuid.uuid4().hex[:8]
    original_secret = settings.secret_key
    setup = await _setup_execution_with_secrets(
        project=project,
        marker=marker,
        sidecar_mode=sidecar_mode,
    )
    execution_id = int(setup["execution_id"])
    case_id = int(setup["case_id"])
    ref = setup["ref"]
    secrets_path = setup["secrets_path"]
    try:
        if sidecar_mode == "rotation":
            # _setup 内部已切到新密钥；这里确保最终仍在“旧密文 + 新密钥”状态。
            assert settings.secret_key != original_secret
        with project_context(
            project["id"], project["stage"], False, domain_id=project["domain_id"]
        ):
            outcome = RunOutcome(
                status=terminal_status,
                pass_flag=terminal_status == "PASS",
                total_score=100.0 if terminal_status == "PASS" else 0.0,
                termination_status="COMPLETED",
                turns_used=1,
                latency_ms=1.0,
                ttft_ms=1.0,
                simulator_tokens=0,
                judge_tokens=0,
                rule_result=None,
                judge_result=None,
                judges=[],
            )
            progress = _RunProgress(
                task_id=None,
                trace_ref=ref,
                has_runtime_secrets=False,
            )
            ok = await CaseExecutor()._finalize(
                execution_id,
                outcome,
                SimpleNamespace(simulator_prompt_version=1, judge_prompt_version=1),
                progress=progress,
            )
            assert ok is True
            assert secrets_path.exists(), "损坏/轮换侧车必须保守保留"
            async with open_bypass_session() as db:
                row = await db.get(ExecutionRecord, execution_id)
                assert row is not None
                assert row.status == terminal_status
                assert row.pass_flag is (terminal_status == "PASS")
                assert row.error_message is None
            trace_data = await trace_store.read_execution_trace(
                project_id=project["id"], ref=ref
            )
            telemetry = (trace_data or {}).get("telemetry") or {}
            assert telemetry.get("runtime_secrets_discarded") is not True
            assert (
                await telemetry_refresh_block_reason(project_id=project["id"], trace_ref=ref)
                == RUNTIME_SECRETS_PRESENT_REASON
            )

            # 终态后的迟到异常不得覆盖 PASS / FAIL
            await CaseExecutor()._mark_error(
                execution_id,
                RuntimeError(f"late error after {terminal_status}"),
                progress=_RunProgress(task_id=None, trace_ref=ref),
            )
            async with open_bypass_session() as db:
                row = await db.get(ExecutionRecord, execution_id)
                assert row is not None
                assert row.status == terminal_status
                assert row.pass_flag is (terminal_status == "PASS")
                assert row.error_message is None
            assert secrets_path.exists()
    finally:
        settings.secret_key = original_secret
        crypto_module._reload_fernets()
        await _cleanup_execution(execution_id, case_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("sidecar_mode", ["corrupt", "rotation"])
async def test_telemetry_scheduler_fail_closed_full_chain_real_files_and_db(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
    sidecar_mode: str,
) -> None:
    await _require_db()
    monkeypatch.setattr(settings, "trace_storage_dir", str(tmp_path))
    project = await _project_info()
    marker = uuid.uuid4().hex[:8]
    original_secret = settings.secret_key
    setup = await _setup_execution_with_secrets(
        project=project,
        marker=marker,
        sidecar_mode=sidecar_mode,
        initial_status="PASS",
    )
    execution_id = int(setup["execution_id"])
    case_id = int(setup["case_id"])
    ref = setup["ref"]
    secrets_path = setup["secrets_path"]
    try:
        candidate = {
            "execution_id": execution_id,
            "project_id": project["id"],
            "stage": project["stage"],
            "domain_id": project["domain_id"],
            "domain_code": project["domain_code"],
            "reclaim_count": 0,
            "status": "PENDING",
            "attempts": 0,
            "provider_id": None,
        }
        before_trace = await trace_store.read_execution_trace(
            project_id=project["id"], ref=ref
        )
        assert before_trace is not None
        before_dump = json.dumps(before_trace, sort_keys=True, ensure_ascii=False)

        # 真实 _load_snapshot 在 sidecar 损坏/密钥轮换时显式抛出，不吞为“无密钥”。
        with pytest.raises(Exception) as load_error:
            await telemetry_scheduler._load_snapshot(
                execution_id,
                project["id"],
                project["stage"],
                project["domain_id"],
                domain_code=project["domain_code"],
            )
        from agent_eval.services.storage.trace_store import RuntimeSecretsReadError

        assert isinstance(load_error.value, RuntimeSecretsReadError)
        assert load_error.value.reason == "decrypt_failed"

        # 真实 process_execution 全链路：消耗一次重试、不写任何遥测载荷、保留 sidecar。
        processed = await telemetry_scheduler.process_execution(candidate)
        assert processed is True
        async with open_bypass_session() as db:
            row = await db.get(ExecutionRecord, execution_id)
            assert row is not None
            assert row.telemetry_status == "PENDING"
            assert row.telemetry_attempts == 1
            assert row.telemetry_next_retry_at is not None
            assert row.status == "PASS"
        assert secrets_path.exists()
        after_trace = await trace_store.read_execution_trace(
            project_id=project["id"], ref=ref
        )
        assert after_trace is not None
        assert json.dumps(after_trace, sort_keys=True, ensure_ascii=False) == before_dump
        assert not (after_trace.get("telemetry") or {}).get("runtime_secrets_discarded")
        assert (
            await telemetry_refresh_block_reason(project_id=project["id"], trace_ref=ref)
            == RUNTIME_SECRETS_PRESENT_REASON
        )

        # 正向对照：恢复为当前密钥可读 sidecar 后，下一轮全链路可正常收口并清理旁路。
        settings.secret_key = original_secret
        crypto_module._reload_fernets()
        await trace_store.write_execution_secrets(
            project_id=project["id"],
            ref=ref,
            values={"READABLE-RUNTIME-SECRET"},
            domain_code=project["domain_code"],
            stage=project["stage"],
        )
        assert secrets_path.exists()
        candidate_next = {
            **candidate,
            "status": "PENDING",
            "attempts": 1,
        }
        processed_ok = await telemetry_scheduler.process_execution(candidate_next)
        assert processed_ok is True
        async with open_bypass_session() as db:
            row = await db.get(ExecutionRecord, execution_id)
            assert row is not None
            assert row.telemetry_status == "FAILED"
            assert row.telemetry_attempts == 2
            assert row.status == "PASS"
        assert not secrets_path.exists()
        after_ok_trace = await trace_store.read_execution_trace(
            project_id=project["id"], ref=ref
        )
        assert after_ok_trace is not None
        telemetry = after_ok_trace.get("telemetry") or {}
        assert telemetry.get("runtime_secrets_discarded") is True
        assert (
            await telemetry_refresh_block_reason(project_id=project["id"], trace_ref=ref)
            != RUNTIME_SECRETS_PRESENT_REASON
        )
    finally:
        settings.secret_key = original_secret
        crypto_module._reload_fernets()
        await _cleanup_execution(execution_id, case_id)
