"""R2-WP-06：清理审计、僵死自愈、MCP 两阶段确认门禁与流式保护。

覆盖 FINAL-28 / FINAL-27（残余）/ FINAL-29 / FINAL-31。依赖本机 PostgreSQL 的用例在不可用时跳过。
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import delete, select, text

from agent_eval.core import audit as audit_module
from agent_eval.core.audit import match_mutation_rule, record_cleanup_audit
from agent_eval.core.config import settings
from agent_eval.core.context import mcp_project_id_var
from agent_eval.core.control_store import control_store
from agent_eval.db.session import open_bypass_session
from agent_eval.models.maintenance import MaintenanceRun
from agent_eval.services.maintenance.cleanup import (
    CLEANUP_LOCK_NAME,
    CleanupService,
    reconcile_stale_maintenance_runs,
)
from agent_eval.services.maintenance.dispatcher import (
    _finish_pending_run,
    cleanup_dispatcher,
    create_pending_run,
    submit_manual_cleanup,
)
from agent_eval.services.maintenance.retention import RetentionPolicy

pytestmark = pytest.mark.asyncio


async def _db_ready() -> bool:
    try:
        async with open_bypass_session() as db:
            await db.execute(text("SELECT 1"))
        return True
    except Exception:
        return False


async def _require_db() -> None:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用，跳过需要落库的验收测试")


# ---------------------------------------------------------------------- #
# FINAL-28：清理审计
# ---------------------------------------------------------------------- #
def test_mutation_rules_cover_cleanup_endpoints() -> None:
    assert match_mutation_rule("POST", "/maintenance/cleanup/run") == (
        "maintenance_run",
        "-",
        "maintenance.cleanup",
    )
    # ARCH-001 审计修复 P0-07：全平台清理审计规则必须匹配 api/v1/ops.py 实际注册的路由
    # ``/ops/maintenance/cleanup/run``；历史占位路径 ``/ops/cleanup/run`` 并不存在，不得再被规则命中。
    from agent_eval.api.v1 import ops

    registered = {getattr(route, "path", "") for route in ops.router.routes}
    assert "/ops/maintenance/cleanup/run" in registered
    assert "/ops/cleanup/run" not in registered
    assert match_mutation_rule("POST", "/ops/maintenance/cleanup/run") == (
        "maintenance_run",
        "-",
        "ops.cleanup",
    )
    assert match_mutation_rule("POST", "/ops/cleanup/run") is None
    assert match_mutation_rule("GET", "/maintenance/cleanup/run") is None
    assert match_mutation_rule("POST", "/maintenance/cleanup/preview") is None


async def test_record_cleanup_audit_writes_detailed_row(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    class _Session:
        def add(self, row: Any) -> None:
            captured.update(
                action=row.action,
                resource=row.resource,
                resource_id=row.resource_id,
                actor_username=row.actor_username,
                detail=row.detail,
                path=row.path,
                method=row.method,
                success=row.success,
            )

        async def scalar(self, stmt: Any) -> None:
            return 7  # 按 actor_username 回查到的 user id

        async def commit(self) -> None:
            captured["committed"] = True

    class _Ctx:
        async def __aenter__(self) -> _Session:
            return _Session()

        async def __aexit__(self, *exc_info: object) -> None:
            return None

    monkeypatch.setattr(audit_module, "open_bypass_session", lambda: _Ctx())
    await record_cleanup_audit(
        actor_id=None,
        actor_username="alice",
        project_id=None,
        scope="platform",
        run_id=42,
        dry_run=False,
        categories={"trace", "execution"},
        trigger="OPS",
        path="/ops/cleanup/run",
    )
    assert captured["action"] == "maintenance:cleanup"
    assert captured["resource"] == "maintenance_run"
    assert captured["resource_id"] == "42"
    assert captured["detail"] == {
        "run_id": 42,
        "dry_run": False,
        "categories": ["execution", "trace"],
        "project_id": None,
        "scope": "platform",
        "trigger": "OPS",
    }
    assert captured["committed"] is True


async def test_record_cleanup_audit_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def _broken() -> Any:
        raise RuntimeError("audit table unavailable")

    monkeypatch.setattr(audit_module, "open_bypass_session", _broken)
    await record_cleanup_audit(
        actor_id=1,
        actor_username="bob",
        project_id=1,
        scope="project",
        run_id=1,
        dry_run=True,
        categories=["trace"],
        trigger="MANUAL",
        path="/maintenance/cleanup/run",
    )  # 不抛错


# ---------------------------------------------------------------------- #
# FINAL-27（残余）：消除双记录与僵死自愈
# ---------------------------------------------------------------------- #
async def _default_project_id() -> int:
    async with open_bypass_session() as db:
        from agent_eval.models.workspace import Project

        pid = await db.scalar(
            select(Project.id).where(Project.code == settings.default_project_code)
        )
        if pid is None:
            pid = await db.scalar(select(Project.id).order_by(Project.id).limit(1))
    assert pid is not None
    return int(pid)


async def _patch_preview(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _preview(self: Any, project: Any, categories: Any, policy: Any) -> dict[str, int]:
        return {category: 1 for category in categories}

    monkeypatch.setattr(CleanupService, "_preview_project", _preview)


async def test_cleanup_service_adopts_existing_pending_run(monkeypatch: pytest.MonkeyPatch) -> None:
    await _require_db()
    await _patch_preview(monkeypatch)
    project_id = await _default_project_id()
    marker = f"r2-adopt-{uuid.uuid4().hex[:6]}"
    run_id = await create_pending_run(
        project_id=project_id,
        dry_run=True,
        categories={"trace"},
        operator=marker,
        trigger="MANUAL",
    )
    try:
        result = await CleanupService(RetentionPolicy.from_settings()).run(
            dry_run=True,
            categories=["trace"],
            operator=marker,
            trigger="MANUAL",
            project_id=project_id,
            existing_run_id=run_id,
        )
        assert result.run_ids == [run_id], "必须原地接管同一条记录，不得新建"
        async with open_bypass_session() as db:
            rows = (
                (
                    await db.execute(
                        select(MaintenanceRun).where(MaintenanceRun.operator == marker)
                    )
                )
                .scalars()
                .all()
            )
            assert len(rows) == 1
            assert rows[0].id == run_id
            assert rows[0].status == "COMPLETED"
    finally:
        async with open_bypass_session() as db:
            await db.execute(delete(MaintenanceRun).where(MaintenanceRun.operator == marker))
            await db.commit()


async def test_manual_cleanup_submission_leaves_single_record(monkeypatch: pytest.MonkeyPatch) -> None:
    """端到端：submit_manual_cleanup → 后台协程 → 只有一条 MaintenanceRun 且终态 COMPLETED。"""
    await _require_db()
    await _patch_preview(monkeypatch)
    project_id = await _default_project_id()
    marker = f"r2-single-{uuid.uuid4().hex[:6]}"
    run_id = await submit_manual_cleanup(
        dry_run=True,
        categories=["trace"],
        operator=marker,
        trigger="MANUAL",
        project_id=project_id,
    )
    try:
        pending = [task for task in cleanup_dispatcher._manual_tasks if not task.done()]
        if pending:
            await asyncio.wait_for(asyncio.gather(*pending), timeout=20)
        async with open_bypass_session() as db:
            rows = (
                (
                    await db.execute(
                        select(MaintenanceRun).where(MaintenanceRun.operator == marker)
                    )
                )
                .scalars()
                .all()
            )
        assert len(rows) == 1, "手动清理不得产生双记录"
        assert rows[0].id == run_id
        assert rows[0].status == "COMPLETED"
        assert sum(int(value) for value in (rows[0].stats or {}).values()) == 1
    finally:
        async with open_bypass_session() as db:
            await db.execute(delete(MaintenanceRun).where(MaintenanceRun.operator == marker))
            await db.commit()


async def test_finish_pending_run_does_not_overwrite_terminal_stats() -> None:
    """m-09：记录已被 cleanup 原地写为 COMPLETED 时，dispatcher 不得用聚合 stats 覆盖。"""
    await _require_db()
    project_id = await _default_project_id()
    marker = f"r2-stats-{uuid.uuid4().hex[:6]}"
    async with open_bypass_session() as db:
        row = MaintenanceRun(
            project_id=project_id,
            job_name="data_cleanup",
            trigger_type="MANUAL",
            operator=marker,
            dry_run=True,
            status="COMPLETED",
            categories=["trace"],
            stats={"trace": 7},
            started_at=datetime.now(),
        )
        db.add(row)
        await db.commit()
        run_id = int(row.id)
    try:
        await _finish_pending_run(
            run_id,
            project_id,
            status="COMPLETED",
            stats={"trace": 0},
            error_message=None,
        )
        async with open_bypass_session() as db:
            reloaded = await db.get(MaintenanceRun, run_id)
            assert reloaded is not None
            assert reloaded.status == "COMPLETED"
            assert reloaded.stats == {"trace": 7}, "终态记录的真实 stats 不得被覆盖"
    finally:
        async with open_bypass_session() as db:
            await db.execute(delete(MaintenanceRun).where(MaintenanceRun.operator == marker))
            await db.commit()


async def test_reconcile_stale_maintenance_runs_marks_failed_when_unlocked() -> None:
    await _require_db()
    project_id = await _default_project_id()
    marker = f"r2-stale-{uuid.uuid4().hex[:6]}"
    async with open_bypass_session() as db:
        stale = MaintenanceRun(
            project_id=project_id,
            job_name="data_cleanup",
            trigger_type="MANUAL",
            operator=marker,
            dry_run=True,
            status="RUNNING",
            categories=["trace"],
            stats={},
            started_at=datetime.now() - timedelta(hours=3),
        )
        pending = MaintenanceRun(
            project_id=project_id,
            job_name="data_cleanup",
            trigger_type="MANUAL",
            operator=marker,
            dry_run=True,
            status="PENDING",
            categories=["trace"],
            stats={},
            started_at=datetime.now() - timedelta(hours=2),
        )
        fresh = MaintenanceRun(
            project_id=project_id,
            job_name="data_cleanup",
            trigger_type="MANUAL",
            operator=marker,
            dry_run=True,
            status="RUNNING",
            categories=["trace"],
            stats={},
            started_at=datetime.now(),
        )
        db.add_all([stale, pending, fresh])
        await db.commit()
        ids = (int(stale.id), int(pending.id), int(fresh.id))

    lock_token = uuid.uuid4().hex
    try:
        assert await control_store.acquire_lock(
            f"{CLEANUP_LOCK_NAME}:p_{project_id}", lock_token, 60
        )
        # 持锁期间：真实在跑，不得被收口
        assert await reconcile_stale_maintenance_runs(stale_minutes=30) == 0
        await control_store.release_lock(f"{CLEANUP_LOCK_NAME}:p_{project_id}", lock_token)

        reconciled = await reconcile_stale_maintenance_runs(stale_minutes=30)
        assert reconciled == 2
        async with open_bypass_session() as db:
            rows = (
                (
                    await db.execute(
                        select(MaintenanceRun).where(MaintenanceRun.id.in_(ids))
                    )
                )
                .scalars()
                .all()
            )
        by_id = {int(row.id): row for row in rows}
        assert by_id[ids[0]].status == "FAILED" and "进程异常中断" in by_id[ids[0]].error_message
        assert by_id[ids[1]].status == "FAILED"
        assert by_id[ids[2]].status == "RUNNING", "未超阈值的记录不得被收口"
    finally:
        await control_store.release_lock(f"{CLEANUP_LOCK_NAME}:p_{project_id}", lock_token)
        async with open_bypass_session() as db:
            await db.execute(delete(MaintenanceRun).where(MaintenanceRun.operator == marker))
            await db.commit()


def test_dispatcher_start_schedules_reconcile_and_cron_loop_covers_it() -> None:
    import inspect
    from pathlib import Path

    from agent_eval.services.maintenance.dispatcher import CleanupDispatcher

    source = inspect.getsource(CleanupDispatcher)
    assert "_reconcile_stale()" in source and "reconcile_stale_maintenance_runs" in source
    cron_source = (
        Path(__file__).resolve().parents[1] / "agent_eval" / "cron_main.py"
    ).read_text(encoding="utf-8")
    assert "reconcile_stale_maintenance_runs()" in cron_source


# ---------------------------------------------------------------------- #
# FINAL-29 / FINAL-31：MCP 两阶段确认与 202 适配
# ---------------------------------------------------------------------- #
class _FakeBackend:
    """记录 MCP 工具对内部 API 的调用，按路径返回预置响应。"""

    def __init__(self, responses: dict[str, Any] | None = None) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.responses = responses or {}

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
        key = f"{method.upper()} {path}"
        if key in self.responses:
            value = self.responses[key]
            return value() if callable(value) else value
        if path.endswith("/maintenance/cleanup/preview"):
            return {"projects": 2, "estimates": {"trace": 120}}
        if method.upper() == "GET" and path.startswith("/tasks/"):
            return {"id": 5, "name": "在跑任务", "status": "RUNNING", "finished_cases": 3}
        if method.upper() == "GET" and path.endswith("/revisions"):
            return {"items": [{"version": 2}, {"version": 1}]}
        if path.endswith("/maintenance/cleanup/run"):
            return {"run_id": 99, "status": "PENDING", "message": "已受理"}
        return {"ok": True}


async def test_run_cleanup_real_delete_requires_two_step_confirmation(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_eval.mcp.tools.admin import manage_maintenance

    monkeypatch.setattr(settings, "cleanup_dry_run", False)
    backend = _FakeBackend()
    payload = {"dry_run": False, "categories": ["trace"]}

    first = await manage_maintenance(backend, action="run_cleanup", payload=dict(payload))  # type: ignore[arg-type]
    assert first.ok is True
    assert first.data["confirm_required"] is True
    token = first.data["confirm_token"]
    assert first.data["expires_in"] == 120
    assert first.data["preview"] == {"projects": 2, "estimates": {"trace": 120}}
    assert not any(path.endswith("/maintenance/cleanup/run") for _, path, _ in backend.calls), "首次调用绝不执行清理"
    assert ("POST", "/maintenance/cleanup/preview") in [(m, p) for m, p, _ in backend.calls]

    second = await manage_maintenance(
        backend,  # type: ignore[arg-type]
        action="run_cleanup",
        payload={**payload, "confirm_token": token},
    )
    assert second.ok is True
    run_calls = [call for call in backend.calls if call[1].endswith("/maintenance/cleanup/run")]
    assert len(run_calls) == 1
    assert run_calls[0][2]["json"] == {"dry_run": False, "categories": ["trace"]}, "confirm_token 不得透传后端"
    assert second.data["cleanup"]["run_id"] == 99
    assert second.data["cleanup"]["status"] == "PENDING"
    assert any("list_runs" in hint for hint in second.hints), "提示用 list_runs 查询异步状态"


async def test_run_cleanup_dry_run_needs_no_confirmation(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_eval.mcp.tools.admin import manage_maintenance

    monkeypatch.setattr(settings, "cleanup_dry_run", True)
    backend = _FakeBackend()
    result = await manage_maintenance(backend, action="run_cleanup", payload={"dry_run": True})  # type: ignore[arg-type]
    assert result.ok is True
    assert result.data["cleanup"]["dry_run"] is True
    assert result.data["cleanup"]["status"] == "PENDING"
    assert [p for _, p, _ in backend.calls] == ["/maintenance/cleanup/run"]


async def test_confirm_token_rejected_on_param_change_and_single_use(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_eval.mcp.tools.admin import manage_maintenance

    monkeypatch.setattr(settings, "cleanup_dry_run", False)
    backend = _FakeBackend()
    first = await manage_maintenance(  # type: ignore[arg-type]
        backend, action="run_cleanup", payload={"dry_run": False, "categories": ["trace"]}
    )
    token = first.data["confirm_token"]

    # 参数变化（categories 不同）→ 指纹不匹配，拒绝执行并签发新 token
    changed = await manage_maintenance(  # type: ignore[arg-type]
        backend,
        action="run_cleanup",
        payload={"dry_run": False, "categories": ["execution"], "confirm_token": token},
    )
    assert changed.data["confirm_required"] is True
    assert changed.data["confirm_token"] != token
    assert not any(p.endswith("/maintenance/cleanup/run") for _, p, _ in backend.calls)

    # 原 token 已被上一步消费（一次性），再用相同参数也无效
    replay = await manage_maintenance(  # type: ignore[arg-type]
        backend,
        action="run_cleanup",
        payload={"dry_run": False, "categories": ["trace"], "confirm_token": token},
    )
    assert replay.data["confirm_required"] is True
    assert not any(p.endswith("/maintenance/cleanup/run") for _, p, _ in backend.calls)

    # 伪造 / 过期 token
    forged = await manage_maintenance(  # type: ignore[arg-type]
        backend,
        action="run_cleanup",
        payload={"dry_run": False, "categories": ["trace"], "confirm_token": "forged"},
    )
    assert forged.data["confirm_required"] is True


async def test_abort_task_requires_confirmation_then_executes() -> None:
    from agent_eval.mcp.tools.tasks import control_task

    backend = _FakeBackend()
    first = await control_task(backend, task_id=5, action="abort")  # type: ignore[arg-type]
    assert first.ok is True and first.data["confirm_required"] is True
    assert first.data["preview"]["id"] == 5
    assert not any(p.endswith("/abort") for _, p, _ in backend.calls)

    second = await control_task(
        backend,  # type: ignore[arg-type]
        task_id=5,
        action="abort",
        confirm_token=first.data["confirm_token"],
    )
    assert second.ok is True
    assert ("POST", "/tasks/5/abort") in [(m, p) for m, p, _ in backend.calls]
    assert "confirm_token" not in str(backend.calls[-1][2])

    # MCP-03：续做会向被测环境发起真实调用，同样需要两阶段确认
    backend.calls.clear()
    resume_preview = await control_task(backend, task_id=5, action="resume")  # type: ignore[arg-type]
    assert resume_preview.data["confirm_required"] is True
    assert [p for _, p, _ in backend.calls] == ["/tasks/5"]
    backend.calls.clear()
    resumed = await control_task(
        backend,  # type: ignore[arg-type]
        task_id=5,
        action="resume",
        confirm_token=resume_preview.data["confirm_token"],
    )
    assert resumed.ok is True
    assert [p for _, p, _ in backend.calls] == ["/tasks/5/resume"]


async def test_confirm_fingerprint_binds_project_scope() -> None:
    from agent_eval.mcp.confirm import confirm_fingerprint

    token_a = mcp_project_id_var.set(1)
    try:
        in_project = confirm_fingerprint(tool_name="t", action="a", params={"x": 1})
    finally:
        mcp_project_id_var.reset(token_a)
    other = confirm_fingerprint(tool_name="t", action="a", params={"x": 1})
    assert in_project != other


async def test_confirm_token_is_bound_to_actor() -> None:
    """m-07：确认 token 绑定操作者，跨用户截获后无法消费执行。"""
    from agent_eval.core.context import mcp_actor_id_var
    from agent_eval.mcp.confirm import consume_confirm_token, issue_confirm_token

    token_owner = mcp_actor_id_var.set(101)
    try:
        issued = await issue_confirm_token(
            tool_name="t", action="a", params={"x": 1}, preview={}, summary="s"
        )
        confirm_token = issued.data["confirm_token"]
    finally:
        mcp_actor_id_var.reset(token_owner)

    token_other = mcp_actor_id_var.set(202)
    try:
        assert (
            await consume_confirm_token(
                confirm_token, tool_name="t", action="a", params={"x": 1}
            )
            is False
        )
    finally:
        mcp_actor_id_var.reset(token_other)

    token_owner_again = mcp_actor_id_var.set(101)
    try:
        # 原 token 已被上一步消费（一次性）；同 actor 重新签发后应可消费。
        issued_again = await issue_confirm_token(
            tool_name="t", action="a", params={"x": 1}, preview={}, summary="s"
        )
        assert await consume_confirm_token(
            issued_again.data["confirm_token"],
            tool_name="t",
            action="a",
            params={"x": 1},
        )
    finally:
        mcp_actor_id_var.reset(token_owner_again)


async def test_confirm_token_is_bound_to_token_id() -> None:
    """T16（MCP-06）：确认票据绑定签发它的令牌，同一用户的其他令牌不能复用。"""
    from agent_eval.core.context import mcp_actor_id_var, mcp_token_id_var
    from agent_eval.mcp.confirm import consume_confirm_token, issue_confirm_token

    actor = mcp_actor_id_var.set(303)
    issuing_token = mcp_token_id_var.set(1)
    try:
        issued = await issue_confirm_token(
            tool_name="control_task", action="abort", params={"task_id": 5}, preview={}, summary="s"
        )
        confirm_token = issued.data["confirm_token"]
    finally:
        mcp_token_id_var.reset(issuing_token)

    other_token = mcp_token_id_var.set(2)
    try:
        assert (
            await consume_confirm_token(
                confirm_token, tool_name="control_task", action="abort", params={"task_id": 5}
            )
            is False
        ), "同一用户的另一枚令牌不得复用确认票据"
    finally:
        mcp_token_id_var.reset(other_token)

    same_token = mcp_token_id_var.set(1)
    try:
        # 票据已被上一步消费（一次性）；用签发令牌重新签发后可正常消费
        reissued = await issue_confirm_token(
            tool_name="control_task", action="abort", params={"task_id": 5}, preview={}, summary="s"
        )
        assert await consume_confirm_token(
            reissued.data["confirm_token"],
            tool_name="control_task",
            action="abort",
            params={"task_id": 5},
        )
    finally:
        mcp_token_id_var.reset(same_token)
        mcp_actor_id_var.reset(actor)


async def test_rollback_case_requires_confirmation() -> None:
    from agent_eval.mcp.tools.cases import case_governance

    backend = _FakeBackend()
    first = await case_governance(  # type: ignore[arg-type]
        backend, action="rollback", case_id=12, payload={"version": 1}
    )
    assert first.ok is True and first.data["confirm_required"] is True
    assert first.data["preview"]["items"][0]["version"] == 2
    assert not any(p.endswith("/rollback") for _, p, _ in backend.calls)

    second = await case_governance(  # type: ignore[arg-type]
        backend,
        action="rollback",
        case_id=12,
        payload={"version": 1},
        confirm_token=first.data["confirm_token"],
    )
    assert second.ok is True
    assert ("POST", "/cases/12/rollback") in [(m, p) for m, p, _ in backend.calls]

    # 非破坏性治理动作不需要确认
    backend.calls.clear()
    await case_governance(backend, action="review", case_id=12)  # type: ignore[arg-type]
    assert [p for _, p, _ in backend.calls] == ["/cases/12/review"]


def test_invalid_confirm_result_is_structured_rejection() -> None:
    from agent_eval.mcp.confirm import invalid_confirm_result

    result = invalid_confirm_result(summary="终止任务")
    assert result.ok is False
    assert result.error.code == "CONFIRM_REQUIRED"
    assert result.error.status_code == 428
    assert "未执行" in result.summary


# ---------------------------------------------------------------------- #
# FINAL-31：request_text 流式截断
# ---------------------------------------------------------------------- #
def _streaming_app(body: bytes, *, status_code: int = 200, chunk: int = 1024):
    async def app(scope: Any, receive: Any, send: Any) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": status_code,
                "headers": [(b"content-type", b"application/x-ndjson")],
            }
        )
        for start in range(0, max(1, len(body)), chunk):
            piece = body[start : start + chunk]
            if piece:
                await send({"type": "http.response.body", "body": piece, "more_body": True})
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    return app


async def test_request_text_streams_and_truncates_at_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_eval.mcp.client import InternalBackendClient

    monkeypatch.setattr(settings, "mcp_raw_max_bytes", 2000)
    big = ("x" * 100 + "\n").encode() * 300  # ~30KB
    client = InternalBackendClient(_streaming_app(big), base_url="http://t")
    token = mcp_project_id_var.set(1)
    try:
        # PAT 上下文：直接带 Bearer，不走登录
        from agent_eval.core.context import mcp_token_var

        pat_token = mcp_token_var.set("ae_pat_test")
        try:
            text = await client.request_text("GET", "/tasks/1/export")
        finally:
            mcp_token_var.reset(pat_token)
        assert "已截断" in text
        assert len(text.encode("utf-8")) <= 2000 + 200
        assert text.startswith("x" * 100)

        small = ("y" * 50 + "\n").encode() * 3
        small_client = InternalBackendClient(_streaming_app(small), base_url="http://t")
        pat_token = mcp_token_var.set("ae_pat_test")
        try:
            small_text = await small_client.request_text("GET", "/tasks/1/export")
        finally:
            mcp_token_var.reset(pat_token)
            await small_client.aclose()
        assert small_text == small.decode("utf-8")
        assert "已截断" not in small_text
    finally:
        mcp_project_id_var.reset(token)
        await client.aclose()


async def test_request_text_raises_backend_error_on_http_error() -> None:
    from agent_eval.mcp.client import BackendError, InternalBackendClient

    client = InternalBackendClient(
        _streaming_app(b'{"code":"NOT_FOUND"}', status_code=404), base_url="http://t"
    )
    from agent_eval.core.context import mcp_token_var

    pat_token = mcp_token_var.set("ae_pat_test")
    try:
        with pytest.raises(BackendError) as captured:
            await client.request_text("GET", "/tasks/1/export")
        assert captured.value.status_code == 404
    finally:
        mcp_token_var.reset(pat_token)
        await client.aclose()


def test_internal_client_never_follows_redirects() -> None:
    from agent_eval.mcp.client import InternalBackendClient

    client = InternalBackendClient(_streaming_app(b""), base_url="http://t")
    assert client._client().follow_redirects is False
