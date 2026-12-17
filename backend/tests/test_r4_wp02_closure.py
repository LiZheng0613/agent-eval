"""R4-WP02 回归：MCP 导出预检、Triage 跨环境一致、deprecate 确认与流式报表完整统计。"""

from __future__ import annotations

import json
import secrets
import uuid
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any, Self
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from openpyxl import load_workbook
from sqlalchemy import delete, func, select
from test_arch007_mcp import FakeClient
from test_case_history_export import _case as _history_case
from test_case_history_export import _row as _history_row
from test_rbac_and_onboarding import _make_user, _project
from test_task_result_export import _metrics as _task_metrics
from test_task_result_export import _row as _task_row
from test_task_result_export import _task as _batch_task

from agent_eval.api.v1 import cases as cases_api
from agent_eval.core.context import (
    mcp_actor_id_var,
    mcp_allowed_projects_var,
    mcp_connection_project_var,
    mcp_project_id_var,
    mcp_scopes_var,
    mcp_token_id_var,
    mcp_token_scope_type_var,
    mcp_token_var,
)
from agent_eval.core.security import hash_api_token
from agent_eval.db.base import now
from agent_eval.db.session import open_bypass_session
from agent_eval.main import app
from agent_eval.mcp.client import InternalBackendClient
from agent_eval.mcp.tools import executions as executions_tool
from agent_eval.mcp.tools import guarded
from agent_eval.mcp.tools import infra as infra_tool
from agent_eval.models.environment import Environment
from agent_eval.models.execution import ExecutionRecord
from agent_eval.models.task import BatchTask
from agent_eval.models.test_case import TestCase
from agent_eval.models.user import SysAuditLog, SysUser
from agent_eval.models.workspace import Project, ProjectMember, SysApiToken
from agent_eval.services.batch_failure import compute_batch_failure_analytics
from agent_eval.services.io.case_history_report import iter_case_history_jsonl
from agent_eval.services.io.streaming_excel import (
    write_case_history_workbook,
    write_task_results_workbook,
)
from agent_eval.services.triage import service as triage_service

pytestmark = [pytest.mark.asyncio, pytest.mark.postgres_rls]


class _PatContext:
    def __init__(
        self,
        *,
        raw_pat: str,
        project_id: int,
        user_id: int,
        token_id: int,
        scopes: frozenset[str],
    ) -> None:
        self.values = {
            mcp_token_var: raw_pat,
            mcp_project_id_var: project_id,
            mcp_connection_project_var: project_id,
            mcp_scopes_var: scopes,
            mcp_actor_id_var: user_id,
            mcp_token_scope_type_var: "PROJECT",
            mcp_token_id_var: token_id,
            mcp_allowed_projects_var: None,
        }
        self.tokens: list[tuple[object, object]] = []

    def __enter__(self) -> Self:
        for var, value in self.values.items():
            self.tokens.append((var, var.set(value)))
        return self

    def __exit__(self, *_exc: object) -> None:
        for var, token in reversed(self.tokens):
            var.reset(token)


async def _tool_payload(factory: object) -> dict:
    result = await guarded(factory, summary="测试导出")  # type: ignore[arg-type]
    return dict(getattr(result, "structuredContent", None) or {})


# --------------------------------------------------------------------------- #
# R4-A08：MCP 导出预检（无权限/跨项目/不存在拒绝且不签票；有权 PAT 200）
# --------------------------------------------------------------------------- #
async def test_r4_a08_mcp_export_preflight_and_authorized_download() -> None:
    sfx = uuid.uuid4().hex[:6]
    user_id: int | None = None
    token_id: int | None = None
    qa_task_id: int | None = None
    max_audit = 0
    try:
        async with open_bypass_session() as db:
            max_audit = int((await db.scalar(select(func.max(SysAuditLog.id)))) or 0)
            dev = await _project(db, "ask-bill-dev")
            qa = await _project(db, "ask-bill-qa")
            task_id = await db.scalar(
                select(ExecutionRecord.task_id)
                .join(BatchTask, BatchTask.id == ExecutionRecord.task_id)
                .where(BatchTask.project_id == int(dev.id))
                .limit(1)
            )
            if task_id is None:
                pytest.skip("seed task/execution unavailable")
            case_id = await db.scalar(
                select(ExecutionRecord.case_id)
                .where(ExecutionRecord.task_id == int(task_id))
                .limit(1)
            )
            qa_task = BatchTask(
                project_id=int(qa.id),
                code=f"R4A08-QA-{sfx}",
                name="R4A08 qa task",
                status="FAILED",
                case_ids=[],
                total_cases=0,
            )
            db.add(qa_task)
            user = await _make_user(
                db,
                f"r4a08_{sfx}",
                project_memberships=(("ask-bill-dev", "PROJECT_OWNER"),),
            )
            user_id = int(user.id)
            raw_pat = "ae_pat_" + secrets.token_urlsafe(24)
            token = SysApiToken(
                user_id=user_id,
                project_id=int(dev.id),
                name=f"r4a08-{sfx}",
                token_prefix=raw_pat[:16],
                token_hash=hash_api_token(raw_pat),
                scopes=["task:read"],
                scope_type="PROJECT",
                expires_at=now() + timedelta(days=1),
            )
            db.add(token)
            await db.flush()
            token_id = int(token.id)
            qa_task_id = int(qa_task.id)
            await db.commit()
            dev_id = int(dev.id)

        async def _set_scopes(scopes: list[str]) -> None:
            async with open_bypass_session() as db:
                row = await db.get(SysApiToken, token_id)
                assert row is not None
                row.scopes = list(scopes)
                await db.commit()

        client = InternalBackendClient(app)
        ticket_calls = {"n": 0}
        original_ticket = client.download_ticket

        async def _counting_ticket() -> dict:
            ticket_calls["n"] += 1
            return await original_ticket()

        client.download_ticket = _counting_ticket  # type: ignore[method-assign]
        try:
            # 1) 无 task:export 的 task:read PAT：所有 xlsx / jsonl+gzip 分支均 403
            with _PatContext(
                raw_pat=raw_pat,
                project_id=dev_id,
                user_id=user_id,
                token_id=token_id,
                scopes=frozenset({"task:read"}),
            ):
                cases = [
                    await _tool_payload(
                        lambda: executions_tool.task_export_info(
                            client, task_id=int(task_id), format="xlsx"
                        )
                    ),
                    await _tool_payload(
                        lambda: executions_tool.task_export_info(
                            client,
                            task_id=int(task_id),
                            format="jsonl",
                            compress="gzip",
                        )
                    ),
                    await _tool_payload(
                        lambda: executions_tool.export_results(
                            client,
                            target="task_results",
                            target_id=int(task_id),
                            format="xlsx",
                        )
                    ),
                    await _tool_payload(
                        lambda: executions_tool.export_results(
                            client,
                            target="task_results",
                            target_id=int(task_id),
                            format="jsonl",
                            compress="gzip",
                        )
                    ),
                    await _tool_payload(
                        lambda: executions_tool.export_results(
                            client,
                            target="task_rounds",
                            target_id=int(task_id),
                            format="xlsx",
                        )
                    ),
                    await _tool_payload(
                        lambda: executions_tool.export_results(
                            client,
                            target="case_executions",
                            target_id=int(case_id),
                            format="xlsx",
                        )
                    ),
                ]
                for payload in cases:
                    assert payload.get("ok") is False, payload
                    assert payload["error"]["status_code"] == 403, payload
                    assert "web_url" not in payload
                assert ticket_calls["n"] == 0

            # 2) 仅 case:read PAT 仍 403 且不签票
            await _set_scopes(["case:read"])
            with _PatContext(
                raw_pat=raw_pat,
                project_id=dev_id,
                user_id=user_id,
                token_id=token_id,
                scopes=frozenset({"case:read"}),
            ):
                payload = await _tool_payload(
                    lambda: executions_tool.task_export_info(
                        client, task_id=int(task_id), format="xlsx"
                    )
                )
                assert payload.get("ok") is False
                assert payload["error"]["status_code"] == 403
                assert ticket_calls["n"] == 0

            # 2b) R5-A09：仅持 task:export（缺 task:read）仍 403 且不签票，与真实路由权限一致
            await _set_scopes(["task:export"])
            with _PatContext(
                raw_pat=raw_pat,
                project_id=dev_id,
                user_id=user_id,
                token_id=token_id,
                scopes=frozenset({"task:export"}),
            ):
                for factory in (
                    lambda: executions_tool.task_export_info(
                        client, task_id=int(task_id), format="xlsx"
                    ),
                    lambda: executions_tool.export_results(
                        client,
                        target="task_results",
                        target_id=int(task_id),
                        format="xlsx",
                    ),
                ):
                    payload = await _tool_payload(factory)
                    assert payload.get("ok") is False, payload
                    assert payload["error"]["status_code"] == 403, payload
                    assert "web_url" not in payload
                assert ticket_calls["n"] == 0

            # 3) 有 task:export：不存在任务 / 跨项目任务 -> 404；不签票
            await _set_scopes(["task:read", "task:export"])
            with _PatContext(
                raw_pat=raw_pat,
                project_id=dev_id,
                user_id=user_id,
                token_id=token_id,
                scopes=frozenset({"task:read", "task:export"}),
            ):
                missing = await _tool_payload(
                    lambda: executions_tool.task_export_info(
                        client, task_id=999_999_999, format="xlsx"
                    )
                )
                assert missing.get("ok") is False
                assert missing["error"]["status_code"] == 404
                cross = await _tool_payload(
                    lambda: executions_tool.task_export_info(
                        client, task_id=qa_task_id, format="xlsx"
                    )
                )
                assert cross.get("ok") is False
                assert cross["error"]["status_code"] == 404
                assert ticket_calls["n"] == 0

                # 4) 有权 PAT：xlsx / jsonl+gzip 真实下载 200
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://t"
                ) as http:
                    for fmt, compress in (("xlsx", "none"), ("jsonl", "gzip")):
                        payload = await _tool_payload(
                            lambda fmt=fmt, compress=compress: executions_tool.task_export_info(
                                client,
                                task_id=int(task_id),
                                format=fmt,
                                compress=compress,
                            )
                        )
                        assert payload.get("ok") is True, payload
                        url = urlparse(payload["web_url"])
                        assert parse_qs(url.query).get("ticket")
                        resp = await http.get(f"{url.path}?{url.query}")
                        assert resp.status_code == 200, (fmt, compress, resp.text[:200])
                    for fmt, compress in (("xlsx", "none"), ("jsonl", "gzip")):
                        payload = await _tool_payload(
                            lambda fmt=fmt, compress=compress: executions_tool.export_results(
                                client,
                                target="task_results",
                                target_id=int(task_id),
                                format=fmt,
                                compress=compress,
                            )
                        )
                        assert payload.get("ok") is True, payload
                        url = urlparse(payload["web_url"])
                        resp = await http.get(f"{url.path}?{url.query}")
                        assert resp.status_code == 200, (fmt, compress, resp.text[:200])
            assert ticket_calls["n"] >= 4

            # 5) case_executions 有权（case:read + case:export）预检通过并可下载
            await _set_scopes(["task:read", "case:read", "case:export"])
            with _PatContext(
                raw_pat=raw_pat,
                project_id=dev_id,
                user_id=user_id,
                token_id=token_id,
                scopes=frozenset({"task:read", "case:read", "case:export"}),
            ):
                payload = await _tool_payload(
                    lambda: executions_tool.export_results(
                        client,
                        target="case_executions",
                        target_id=int(case_id),
                        format="xlsx",
                    )
                )
                assert payload.get("ok") is True, payload
                url = urlparse(payload["web_url"])
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://t"
                ) as http:
                    resp = await http.get(f"{url.path}?{url.query}")
                    assert resp.status_code == 200, resp.text[:200]
        finally:
            await client.aclose()
    finally:
        async with open_bypass_session() as db:
            if max_audit:
                await db.execute(delete(SysAuditLog).where(SysAuditLog.id > max_audit))
            if token_id is not None:
                await db.execute(delete(SysApiToken).where(SysApiToken.id == token_id))
            if user_id is not None:
                await db.execute(
                    delete(ProjectMember).where(ProjectMember.user_id == user_id)
                )
                await db.execute(delete(SysUser).where(SysUser.id == user_id))
            if qa_task_id is not None:
                await db.execute(delete(BatchTask).where(BatchTask.id == qa_task_id))
            await db.commit()


# --------------------------------------------------------------------------- #
# R4-A09：同一用例跨环境重试时 Triage 环境/时间窗下推与 BatchFailure 一致
# --------------------------------------------------------------------------- #
async def test_r4_a09_triage_environment_and_time_window_pushdown() -> None:
    sfx = uuid.uuid4().hex[:6]
    async with open_bypass_session() as db:
        try:
            project = (
                await db.execute(select(Project).where(Project.code == "ask-bill-dev"))
            ).scalar_one()
            env = Environment(
                project_id=int(project.id),
                code=f"r4a09-{sfx}",
                name="R4A09 env",
                base_url="http://127.0.0.1:8002",
                visibility="PERSONAL",
            )
            db.add(env)
            await db.flush()
            env_id = int(env.id)
            cases = [
                TestCase(
                    project_id=int(project.id),
                    code=f"R4A09-{sfx}-{idx}",
                    name=f"R4A09 case {idx}",
                    case_type="SINGLE",
                    query="q",
                    tags=["T1"],
                    lineage_key=uuid.uuid4().hex,
                )
                for idx in (1, 2, 3)
            ]
            db.add_all(cases)
            await db.flush()
            task = BatchTask(
                project_id=int(project.id),
                code=f"R4A09-T-{sfx}",
                name=f"R4A09 task {sfx}",
                status="FAILED",
                case_ids=[int(c.id) for c in cases],
                total_cases=3,
                environment_id=None,
            )
            db.add(task)
            await db.flush()
            task_id = int(task.id)
            base = now()
            executions = [
                # C1：先在 env A 失败（2h 前），后在 UNBOUND 失败（10min 前，全局最新）
                ExecutionRecord(
                    project_id=int(project.id),
                    trace_uid=f"trace-r4a09-{sfx}-c1-env",
                    task_id=task_id,
                    case_id=int(cases[0].id),
                    case_version=1,
                    environment_id=env_id,
                    source="BATCH",
                    status="ERROR",
                    pass_flag=False,
                    total_score=0.0,
                    error_kind="ENV",
                    error_message="boom env",
                    started_at=base - timedelta(hours=2, minutes=1),
                    finished_at=base - timedelta(hours=2),
                ),
                ExecutionRecord(
                    project_id=int(project.id),
                    trace_uid=f"trace-r4a09-{sfx}-c1-unbound",
                    task_id=task_id,
                    case_id=int(cases[0].id),
                    case_version=1,
                    environment_id=None,
                    source="BATCH",
                    status="ERROR",
                    pass_flag=False,
                    total_score=0.0,
                    error_kind="ENV",
                    error_message="boom unbound",
                    started_at=base - timedelta(minutes=11),
                    finished_at=base - timedelta(minutes=10),
                ),
                # C2：env A 失败（3h 前）
                ExecutionRecord(
                    project_id=int(project.id),
                    trace_uid=f"trace-r4a09-{sfx}-c2-env",
                    task_id=task_id,
                    case_id=int(cases[1].id),
                    case_version=1,
                    environment_id=env_id,
                    source="BATCH",
                    status="FAIL",
                    pass_flag=False,
                    total_score=50.0,
                    error_kind="ENV",
                    error_message="boom c2",
                    started_at=base - timedelta(hours=3, minutes=1),
                    finished_at=base - timedelta(hours=3),
                ),
                # C3：env A 失败（10 天前）
                ExecutionRecord(
                    project_id=int(project.id),
                    trace_uid=f"trace-r4a09-{sfx}-c3-env",
                    task_id=task_id,
                    case_id=int(cases[2].id),
                    case_version=1,
                    environment_id=env_id,
                    source="BATCH",
                    status="ERROR",
                    pass_flag=False,
                    total_score=0.0,
                    error_kind="ENV",
                    error_message="boom c3",
                    started_at=base - timedelta(days=10, minutes=1),
                    finished_at=base - timedelta(days=10),
                ),
            ]
            db.add_all(executions)
            await db.flush()
            c1_env_id = int(executions[0].id)
            c1_unbound_id = int(executions[1].id)
            c2_id = int(executions[2].id)
            c3_id = int(executions[3].id)

            summary_env = await triage_service.triage_summary(
                db,
                task,
                allow_write=False,
                environment_id=env_id,
                range_key="30d",
                until=base,
            )
            assert summary_env.total == 3
            items_env, total_env = await triage_service.triage_items(
                db,
                task,
                allow_write=False,
                environment_id=env_id,
                range_key="30d",
                until=base,
                scope="actionable",
            )
            assert total_env == 3
            assert {int(item.execution.id) for item in items_env} == {
                c1_env_id,
                c2_id,
                c3_id,
            }
            clusters_env = await triage_service.triage_clusters(
                db,
                task,
                allow_write=False,
                environment_id=env_id,
                range_key="30d",
                until=base,
            )
            assert sum(cluster.total for cluster in clusters_env) == 3

            summary_7d = await triage_service.triage_summary(
                db,
                task,
                allow_write=False,
                environment_id=env_id,
                range_key="7d",
                until=base,
            )
            assert summary_7d.total == 2
            items_7d, total_7d = await triage_service.triage_items(
                db,
                task,
                allow_write=False,
                environment_id=env_id,
                range_key="7d",
                until=base,
                scope="actionable",
            )
            assert total_7d == 2
            assert {int(item.execution.id) for item in items_7d} == {
                c1_env_id,
                c2_id,
            }

            summary_unbound = await triage_service.triage_summary(
                db,
                task,
                allow_write=False,
                environment_id=0,
                range_key="30d",
                until=base,
            )
            assert summary_unbound.total == 1
            items_unbound, total_unbound = await triage_service.triage_items(
                db,
                task,
                allow_write=False,
                environment_id=0,
                range_key="30d",
                until=base,
                scope="actionable",
            )
            assert total_unbound == 1
            assert int(items_unbound[0].execution.id) == c1_unbound_id
            clusters_unbound = await triage_service.triage_clusters(
                db,
                task,
                allow_write=False,
                environment_id=0,
                range_key="30d",
                until=base,
            )
            assert sum(cluster.total for cluster in clusters_unbound) == 1

            prefix = f"R4A09-{sfx}"
            bf_env = await compute_batch_failure_analytics(
                db,
                range_key="30d",
                environment_id=env_id,
                keyword=prefix,
            )
            assert bf_env.summary.cases == 3
            assert sum(cluster.cases for cluster in bf_env.clusters) == 3
            bf_unbound = await compute_batch_failure_analytics(
                db,
                range_key="30d",
                environment_id=0,
                keyword=prefix,
            )
            assert bf_unbound.summary.cases == 1
            bf_all = await compute_batch_failure_analytics(
                db,
                range_key="30d",
                keyword=prefix,
            )
            assert bf_all.summary.cases == 3
        finally:
            await db.rollback()


# --------------------------------------------------------------------------- #
# R4-A10：deprecate 纳入 UNMASK_EXEMPT_ACTIONS，第二次同参数同 token 即执行
# --------------------------------------------------------------------------- #
async def test_r4_a10_deprecate_mask_false_single_confirm() -> None:
    tokens = [
        (mcp_actor_id_var, mcp_actor_id_var.set(8803)),
        (mcp_token_id_var, mcp_token_id_var.set(92)),
        (mcp_project_id_var, mcp_project_id_var.set(1)),
        (mcp_token_scope_type_var, mcp_token_scope_type_var.set("PROJECT")),
    ]
    try:
        client = FakeClient(
            {
                ("GET", "/telemetry-providers/55/impact"): {
                    "provider_id": 55,
                    "affected_environments": 0,
                },
                ("POST", "/telemetry-providers/55/deprecate"): {
                    "id": 55,
                    "deprecated_at": "2026-12-17T00:00:00",
                },
            }
        )
        first = await infra_tool.manage_telemetry_provider(
            client,
            action="deprecate",
            provider_id=55,
            mask_secrets=False,
        )
        assert first.ok is True
        assert first.data["confirm_required"] is True
        token = first.data["confirm_token"]
        assert not any(
            call[0] == "POST" and call[1].endswith("/deprecate")
            for call in client.calls
        )
        second = await infra_tool.manage_telemetry_provider(
            client,
            action="deprecate",
            provider_id=55,
            mask_secrets=False,
            confirm_token=token,
        )
        assert second.ok is True, second
        assert second.data.get("confirm_required") is not True
        assert ("POST", "/telemetry-providers/55/deprecate") in {
            (call[0], call[1]) for call in client.calls
        }
    finally:
        for var, tok in reversed(tokens):
            var.reset(tok)  # type: ignore[attr-defined]


# --------------------------------------------------------------------------- #
# R4-A11：流式任务/用例历史工作簿完整概览与问题清单下拉；JSONL stats 完整
# --------------------------------------------------------------------------- #
async def test_r4_a11_streaming_workbooks_restore_overview_and_issue_ordering(
    tmp_path,
) -> None:
    async def task_rows():
        yield _task_row(
            execution_id=2001,
            case_code="B-FAIL",
            status="失败",
            status_code="FAIL",
            pass_flag="否",
            priority="P2",
            total_score=50.0,
            error_kind="模型异常",
            root_cause="答案组织错误",
        )
        yield _task_row(
            execution_id=2002,
            case_code="A-ERR",
            status="异常",
            status_code="ERROR",
            pass_flag="否",
            priority="P0",
            total_score=0.0,
            error_kind="环境异常",
            root_cause="取数错误",
        )

    task_path = tmp_path / "task_stream.xlsx"
    await write_task_results_workbook(
        str(task_path),
        _batch_task(),
        _task_metrics(),
        task_rows(),
        environment_name="QA 环境",
        scope_label="用例最新",
        exported_by="admin",
        exported_at=now(),
        include_raw=False,
        total_rows=2,
        borderline_score=70.0,
        history_rates={},
        base_url="http://example.test",
    )
    workbook = load_workbook(task_path)
    overview = workbook["执行概览"]
    overview_labels = {
        str(row[0])
        for row in overview.iter_rows(values_only=True)
        if row and row[0] is not None
    }
    for label in (
        "基本信息",
        "任务描述",
        "执行方式",
        "版本信息",
        "执行配置",
        "状态与耗时",
        "结果概览",
        "质量辅助",
        "任务错误信息",
        "导出信息",
    ):
        assert label in overview_labels, (label, overview_labels)
    notes_labels = {
        str(row[0])
        for row in workbook["口径说明"].iter_rows(values_only=True)
        if row and row[0] is not None
    }
    assert "口径速览" in notes_labels
    assert "人工跟进列" in notes_labels
    issues = workbook["问题清单"]
    assert issues["A2"].value == 1
    assert issues["C2"].value == "A-ERR"  # ERROR 严重度高于 FAIL
    assert issues["C3"].value == "B-FAIL"
    validations = issues.data_validations.dataValidation
    assert len(validations) == 1
    assert "用例问题" in (validations[0].formula1 or "")

    async def history_rows():
        yield _history_row(
            execution_id=3001,
            started_at="2026-01-02 10:00:00",
            status="通过",
            status_code="PASS",
            pass_flag="是",
            total_score=90.0,
            case_version=2,
        )
        yield _history_row(
            execution_id=3002,
            started_at="2026-01-03 10:00:00",
            status="失败",
            status_code="FAIL",
            pass_flag="否",
            total_score=40.0,
            case_version=2,
            error_kind="模型异常",
        )

    history_path = tmp_path / "history_stream.xlsx"
    await write_case_history_workbook(
        str(history_path),
        _history_case(),
        history_rows(),
        exported_by="admin",
        exported_at=now(),
        include_sandbox=False,
        total_rows=2,
        base_url="http://example.test",
    )
    history_wb = load_workbook(history_path)
    history_labels = {
        str(row[0])
        for row in history_wb["执行概览"].iter_rows(values_only=True)
        if row and row[0] is not None
    }
    for label in (
        "用例信息",
        "执行统计（全部历史）",
        "版本与来源分布",
        "近 2 次趋势",
        "导出信息",
    ):
        assert label in history_labels, (label, history_labels)
    history_notes = {
        str(row[0])
        for row in history_wb["口径说明"].iter_rows(values_only=True)
        if row and row[0] is not None
    }
    assert {"统计口径", "列说明", "导出说明"} <= history_notes


async def _aiter_rows(rows: list[dict[str, Any]]) -> AsyncIterator[dict[str, Any]]:
    for row in rows:
        yield row


async def test_r4_a11_case_history_jsonl_meta_stats_never_null() -> None:
    rows = [
        _history_row(
            execution_id=4001,
            started_at="2026-01-02 10:00:00",
            status="通过",
            status_code="PASS",
            pass_flag="是",
            total_score=90.0,
            latency_ms=100.0,
            case_version=2,
        ),
        _history_row(
            execution_id=4002,
            started_at="2026-01-03 10:00:00",
            status="失败",
            status_code="FAIL",
            pass_flag="否",
            total_score=50.0,
            latency_ms=300.0,
            case_version=2,
            error_kind="模型异常",
        ),
    ]
    lines = [
        line
        async for line in iter_case_history_jsonl(
            _history_case(),
            _aiter_rows(rows),  # type: ignore[arg-type]
            include_sandbox=False,
            exported_by="admin",
            exported_at=now(),
            row_count=2,
        )
    ]
    meta = json.loads(lines[0])
    assert meta["stats"] is not None
    assert meta["stats"]["total"] == 2
    assert meta["stats"]["pass_rate"] == 50.0
    assert meta["stats"]["avg_score"] == 70.0
    assert len(lines) == 3

    # 真实 DB 轻量 SQL 流式预聚合口径与行级汇总一致
    sfx = uuid.uuid4().hex[:6]
    async with open_bypass_session() as db:
        try:
            project = (
                await db.execute(select(Project).where(Project.code == "ask-bill-dev"))
            ).scalar_one()
            case = TestCase(
                project_id=int(project.id),
                code=f"R4A11-{sfx}",
                name="R4A11 stats",
                case_type="SINGLE",
                query="q",
                lineage_key=uuid.uuid4().hex,
            )
            db.add(case)
            await db.flush()
            base = now()
            db.add_all(
                [
                    ExecutionRecord(
                        project_id=int(project.id),
                        trace_uid=f"trace-r4a11-{sfx}-1",
                        task_id=None,
                        case_id=int(case.id),
                        case_version=1,
                        environment_id=None,
                        source="BATCH",
                        status="PASS",
                        pass_flag=True,
                        total_score=90.0,
                        latency_ms=100.0,
                        started_at=base - timedelta(hours=2),
                        finished_at=base - timedelta(hours=2) + timedelta(seconds=1),
                    ),
                    ExecutionRecord(
                        project_id=int(project.id),
                        trace_uid=f"trace-r4a11-{sfx}-2",
                        task_id=None,
                        case_id=int(case.id),
                        case_version=1,
                        environment_id=None,
                        source="RETRY",
                        status="FAIL",
                        pass_flag=False,
                        total_score=50.0,
                        latency_ms=300.0,
                        error_kind="LLM",
                        started_at=base - timedelta(hours=1),
                        finished_at=base - timedelta(hours=1) + timedelta(seconds=1),
                    ),
                ]
            )
            await db.flush()
            stats = await cases_api._build_case_history_stats(
                db, case, include_sandbox=True
            )
            assert stats["total"] == 2
            assert stats["scored_count"] == 2
            assert stats["pass_count"] == 1
            assert stats["fail_count"] == 1
            assert stats["pass_rate"] == 50.0
            assert stats["avg_score"] == 70.0
            assert stats["max_score"] == 90.0
            assert stats["min_score"] == 50.0
            assert "1×2" in stats["version_distribution"]
            assert "批量执行×1" in stats["source_distribution"]
            assert "失败重跑×1" in stats["source_distribution"]
            assert stats["near_sequence"] == "✓✗"
        finally:
            await db.rollback()
