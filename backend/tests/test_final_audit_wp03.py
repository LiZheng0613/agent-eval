"""FINAL 终审审计修复域 3 回归测试（A3-01 / A3-04 / A3-05 / A3-06 / A3-07 / A3-08）。"""

from __future__ import annotations

import contextlib
import json
import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import delete, event, func, select, text, update

from agent_eval.core import crypto as crypto_module
from agent_eval.core.config import settings
from agent_eval.core.context import CurrentUser, project_context
from agent_eval.core.control_store import control_store
from agent_eval.core.crypto import encrypt_value
from agent_eval.core.security import hash_password
from agent_eval.db.base import now
from agent_eval.db.session import SessionLocal, engine, open_bypass_session
from agent_eval.models.case_triage import CaseTriage, CaseTriageEvent
from agent_eval.models.environment import Environment
from agent_eval.models.execution import ExecutionRecord, JudgeResult
from agent_eval.models.gold_query import FactResult
from agent_eval.models.task import BatchTask
from agent_eval.models.test_case import TestCase
from agent_eval.models.user import SysRole, SysUser
from agent_eval.models.workspace import Project, ProjectMember
from agent_eval.schemas.triage import TriageBulkIn
from agent_eval.services.adapter.extraction import ExtractionContext
from agent_eval.services.adapter.extractor import (
    EXTRACT_MAX_DOCUMENT_BYTES,
    extract_response,
)
from agent_eval.services.engine import queue as queue_module
from agent_eval.services.engine import scheduler as scheduler_module
from agent_eval.services.engine.executor import CaseExecutor, RunOutcome, _RunProgress
from agent_eval.services.engine.scheduler import scheduler
from agent_eval.services.storage import trace_store as trace_store_module
from agent_eval.services.storage.trace_store import (
    RuntimeSecretsReadError,
    trace_store,
)
from agent_eval.services.telemetry import scheduler as telemetry_scheduler
from agent_eval.services.telemetry.refresh_guard import (
    RUNTIME_SECRETS_PRESENT_REASON,
    telemetry_refresh_block_reason,
)
from agent_eval.services.telemetry.runner import TelemetryCollectResult
from agent_eval.services.triage import service as triage_service

DEV_CODE = "ask-bill-dev"


async def _db_ready() -> bool:
    try:
        async with SessionLocal() as db:
            await db.execute(text("SELECT 1"))
        return True
    except Exception:
        return False


async def _require_db() -> None:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用，跳过落库回归测试")


# --------------------------------------------------------------------------- #
# A3-01：超大响应 legacy_fallback 默认值对齐常规路径
# --------------------------------------------------------------------------- #
_A3_AGGREGATE_SPEC: dict[str, Any] = {
    "rules": [
        {
            "id": "stream-answer",
            "path": "$._frames[*]",
            "aggregate": {
                "modes": [
                    {
                        "when": {"path": "$.event", "equals": "answer"},
                        "op": "append",
                        "value": ["$.content"],
                    }
                ],
                "separator": "",
            },
        }
    ]
}


async def test_a3_01_large_response_legacy_fallback_default_matches_normal() -> None:
    spec = {**_A3_AGGREGATE_SPEC, "fallback_content": False}
    mapping = {"final_answer": spec}
    normal_ctx = ExtractionContext(
        payload={"data": {"answer": "legacy-answer"}},
        frames=[],
        content="",
        streaming=False,
    )
    large_ctx = ExtractionContext(
        payload={
            "data": {"answer": "legacy-answer"},
            "pad": "x" * (EXTRACT_MAX_DOCUMENT_BYTES + 2048),
        },
        frames=[],
        content="",
        streaming=True,
    )
    normal_answer, _normal_fields, _normal_trace = await extract_response(
        normal_ctx, mapping
    )
    large_answer, _large_fields, large_trace = await extract_response(
        large_ctx, mapping
    )
    assert normal_answer is None
    assert large_answer == normal_answer, (
        "超大响应路径未配置 legacy_fallback 时不得私自回退旧 FALLBACK_ANSWER_PATHS"
    )
    assert "error" not in (large_trace.get("final_answer") or {})

    legacy_spec = {**spec, "legacy_fallback": True}
    legacy_large, _fields, _trace = await extract_response(
        large_ctx, {"final_answer": legacy_spec}
    )
    assert legacy_large == "legacy-answer"
    legacy_normal, _fields2, _trace2 = await extract_response(
        normal_ctx, {"final_answer": legacy_spec}
    )
    assert legacy_large == legacy_normal


# --------------------------------------------------------------------------- #
# A3-04：.secrets.enc 损坏/密钥轮换不得静默当作无密钥
# --------------------------------------------------------------------------- #
class _FakeCommitDB:
    def __init__(self, record: Any) -> None:
        self.record = record
        self.committed = False

    async def scalar(self, _stmt: Any) -> Any:
        return self.record

    async def get(self, _model: Any, _pk: int) -> Any:
        return None

    async def commit(self) -> None:
        self.committed = True


def _fake_scoped_session(db: _FakeCommitDB):
    @contextlib.asynccontextmanager
    async def _cm(*_args: Any, **_kwargs: Any) -> AsyncIterator[_FakeCommitDB]:
        yield db

    return _cm


async def test_a3_04_secrets_sidecar_corrupt_and_key_rotation_fail_closed(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "trace_storage_dir", str(tmp_path))
    project_id = 930_101
    execution_id = 1
    ref_info = await trace_store.write_turn_payload(
        project_id=project_id,
        execution_id=execution_id,
        task_id=None,
        turn_index=0,
        payload={"turns": {"0": {"final_answer": "ok"}}},
    )
    ref = ref_info.ref
    secrets_path = trace_store._secrets_path(ref, project_id)
    assert not secrets_path.exists()
    assert await trace_store.execution_secrets_exist(
        project_id=project_id, ref=ref
    ) is False
    assert (
        await trace_store.read_execution_secrets(project_id=project_id, ref=ref)
        == set()
    )

    await trace_store.write_execution_secrets(
        project_id=project_id, ref=ref, values={"RUNTIME-A3-TOKEN"}
    )
    assert secrets_path.exists()
    assert await trace_store.read_execution_secrets(
        project_id=project_id, ref=ref
    ) == {"RUNTIME-A3-TOKEN"}

    # 1) 密文损坏 / 解密失败：显式异常，不得返回空集、不得删除文件、守卫必须拒绝重拉。
    secrets_path.write_text("enc:v1:not-a-valid-ciphertext", encoding="utf-8")
    with pytest.raises(RuntimeSecretsReadError) as decrypt_failed:
        await trace_store.read_execution_secrets(project_id=project_id, ref=ref)
    assert decrypt_failed.value.reason == "decrypt_failed"
    assert secrets_path.exists()
    assert await trace_store.execution_secrets_exist(
        project_id=project_id, ref=ref
    ) is True
    assert (
        await telemetry_refresh_block_reason(project_id=project_id, trace_ref=ref)
        == RUNTIME_SECRETS_PRESENT_REASON
    )

    # 2) 明文 JSON 损坏（可解密但解析失败）。
    corrupted_json = encrypt_value("{not-json")
    assert corrupted_json is not None
    secrets_path.write_text(corrupted_json, encoding="utf-8")
    with pytest.raises(RuntimeSecretsReadError) as invalid_json:
        await trace_store.read_execution_secrets(project_id=project_id, ref=ref)
    assert invalid_json.value.reason == "invalid_json"
    assert secrets_path.exists()

    # 3) 密钥轮换未配置 SECRET_KEY_PREVIOUS：无法解密必须显式失败且保留旁路。
    original_secret = settings.secret_key
    try:
        settings.secret_key = f"a3-old-{uuid.uuid4().hex}"
        crypto_module._reload_fernets()
        old_cipher = encrypt_value(
            json.dumps(
                {
                    "schema": "agent-eval/execution-trace",
                    "values": ["ROTATED-RUNTIME-SECRET"],
                }
            )
        )
        assert old_cipher is not None
        settings.secret_key = f"a3-new-{uuid.uuid4().hex}"
        crypto_module._reload_fernets()
        secrets_path.write_text(old_cipher, encoding="utf-8")
        with pytest.raises(RuntimeSecretsReadError) as rotated:
            await trace_store.read_execution_secrets(project_id=project_id, ref=ref)
        assert rotated.value.reason == "decrypt_failed"
        assert secrets_path.exists()
        assert (
            await telemetry_refresh_block_reason(project_id=project_id, trace_ref=ref)
            == RUNTIME_SECRETS_PRESENT_REASON
        )
    finally:
        settings.secret_key = original_secret
        crypto_module._reload_fernets()


async def test_a3_04_commit_result_corrupt_sidecar_never_persists_unredacted(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "trace_storage_dir", str(tmp_path))
    project_id = 930_102
    execution_id = 930_102
    ref_info = await trace_store.write_turn_payload(
        project_id=project_id,
        execution_id=execution_id,
        task_id=None,
        turn_index=0,
        payload={"turns": {"0": {"final_answer": "ok"}}},
    )
    ref = ref_info.ref
    await trace_store.write_execution_secrets(
        project_id=project_id, ref=ref, values={"CORRUPT-SIDECAR-SECRET"}
    )
    secrets_path = trace_store._secrets_path(ref, project_id)
    secrets_path.write_text("enc:v1:broken", encoding="utf-8")
    before_trace = await trace_store.read_execution_trace(
        project_id=project_id, ref=ref
    )
    assert before_trace is not None
    before_dump = json.dumps(before_trace, ensure_ascii=False)

    record = SimpleNamespace(
        id=execution_id,
        task_id=None,
        reclaim_count=0,
        status="PASSED",
        telemetry_status="PENDING",
        telemetry_attempts=0,
        telemetry_next_retry_at=None,
    )
    db = _FakeCommitDB(record)
    saved_payloads: list[dict[str, Any]] = []
    deleted: list[dict[str, Any]] = []

    async def _save(**kwargs: Any) -> Any:
        saved_payloads.append(kwargs["payload"])
        return SimpleNamespace()

    async def _delete(**kwargs: Any) -> None:
        deleted.append(kwargs)

    monkeypatch.setattr(
        telemetry_scheduler, "open_scoped_session", _fake_scoped_session(db)
    )
    monkeypatch.setattr(trace_store_module.trace_store, "save_execution_trace", _save)
    monkeypatch.setattr(
        trace_store_module.trace_store, "delete_execution_secrets", _delete
    )

    committed = await telemetry_scheduler._commit_result(
        execution_id=execution_id,
        project_id=project_id,
        stage=None,
        domain_id=None,
        expected_reclaim_count=0,
        expected_status="PENDING",
        expected_attempts=0,
        result=TelemetryCollectResult.complete([]),
        provider_id=None,
        trace_ref=ref,
    )
    assert committed is True
    assert db.committed is True
    assert record.telemetry_status == "PENDING"
    assert record.telemetry_attempts == 1
    assert saved_payloads == [], "不可读 sidecar 时不得写任何未脱敏/任何遥测载荷"
    assert deleted == [], "不可读 sidecar 时绝不删除 .secrets.enc"
    assert secrets_path.exists()
    after_trace = await trace_store.read_execution_trace(
        project_id=project_id, ref=ref
    )
    assert after_trace is not None
    assert not (after_trace.get("telemetry") or {}).get("runtime_secrets_discarded")
    assert (
        json.dumps(after_trace, ensure_ascii=False)
        == before_dump
    )
    assert (
        await telemetry_refresh_block_reason(project_id=project_id, trace_ref=ref)
        == RUNTIME_SECRETS_PRESENT_REASON
    )


async def test_a3_04_process_execution_sidecar_unreadable_consumes_retry_no_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    execution_id = 930_103
    record = SimpleNamespace(
        id=execution_id,
        task_id=None,
        reclaim_count=0,
        status="PASSED",
        telemetry_status="PENDING",
        telemetry_attempts=0,
        telemetry_next_retry_at=None,
    )
    db = _FakeCommitDB(record)
    saved: list[Any] = []
    deleted: list[Any] = []

    async def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeSecretsReadError("旁路文件损坏", reason="decrypt_failed")

    async def _save(**kwargs: Any) -> Any:
        saved.append(kwargs)
        return SimpleNamespace()

    async def _delete(**kwargs: Any) -> None:
        deleted.append(kwargs)

    monkeypatch.setattr(telemetry_scheduler, "_load_snapshot", _boom)
    monkeypatch.setattr(
        telemetry_scheduler, "open_scoped_session", _fake_scoped_session(db)
    )
    monkeypatch.setattr(trace_store_module.trace_store, "save_execution_trace", _save)
    monkeypatch.setattr(
        trace_store_module.trace_store, "delete_execution_secrets", _delete
    )
    candidate = {
        "execution_id": execution_id,
        "project_id": 1,
        "stage": None,
        "reclaim_count": 0,
        "status": "PENDING",
        "attempts": 0,
        "domain_id": None,
        "domain_code": None,
        "provider_id": None,
    }
    assert await telemetry_scheduler.process_execution(candidate) is True
    assert record.telemetry_status == "PENDING"
    assert record.telemetry_attempts == 1
    assert record.telemetry_next_retry_at is not None
    assert saved == []
    assert deleted == []


# --------------------------------------------------------------------------- #
# 公共 DB fixture 辅助
# --------------------------------------------------------------------------- #
async def _project_info() -> dict[str, Any]:
    async with open_bypass_session() as db:
        project = (
            await db.execute(select(Project).where(Project.code == DEV_CODE))
        ).scalar_one()
        return {
            "id": int(project.id),
            "stage": str(project.stage or "DEV"),
            "domain_id": int(project.domain_id) if project.domain_id is not None else None,
        }


async def _make_case(
    project_id: int,
    marker: str,
    *,
    suffix: str = "0",
    owner: str | None = None,
    tags: list[Any] | None = None,
) -> int:
    async with open_bypass_session() as db:
        case = TestCase(
            project_id=project_id,
            code=f"WP03-{marker}-{suffix}",
            name=f"WP03 用例 {suffix} {marker}",
            case_type="SINGLE",
            status="ACTIVE",
            priority="P1",
            tags=list(tags or []),
            owner=owner,
            current_version=1,
            dedupe_hash=f"wp03-{marker}-{suffix}",
            expected_answer="ok",
        )
        db.add(case)
        await db.flush()
        case_id = int(case.id)
        await db.commit()
        return case_id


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
            await db.execute(delete(CaseTriage).where(CaseTriage.task_id == task_id))
            await db.execute(
                delete(ExecutionRecord).where(ExecutionRecord.task_id == task_id)
            )
            from agent_eval.models.task_retry import CaseRetryRequest

            await db.execute(
                delete(CaseRetryRequest).where(CaseRetryRequest.task_id == task_id)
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
            await db.execute(delete(SysUser).where(SysUser.id.in_(user_ids)))
        await db.commit()


# --------------------------------------------------------------------------- #
# A3-05：非内联普通 PENDING 启动不得覆盖 DB/Redis ABORTING
# --------------------------------------------------------------------------- #
async def test_a3_05_non_inline_pending_start_rejects_db_and_redis_aborting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _require_db()
    monkeypatch.setattr(settings, "inline_worker_enabled", False)
    project = await _project_info()
    marker = uuid.uuid4().hex[:8]
    case_id = await _make_case(project["id"], marker)
    task_id: int | None = None
    try:
        async with open_bypass_session() as db:
            task = BatchTask(
                project_id=project["id"],
                code=f"WP03-A305-{marker}",
                name=f"WP03 A305 {marker}",
                status="PENDING",
                control_state="ABORTING",
                case_ids=[case_id],
                total_cases=1,
                concurrency=1,
            )
            db.add(task)
            await db.flush()
            task_id = int(task.id)
            await db.commit()

        assert await queue_module.request_task_start(task_id) is False
        async with open_bypass_session() as db:
            row = await db.get(BatchTask, task_id)
            assert row is not None
            assert row.status == "PENDING"
            assert row.control_state == "ABORTING"
            assert row.start_requested_at is None
            count = await db.scalar(
                select(func.count())
                .select_from(ExecutionRecord)
                .where(ExecutionRecord.task_id == task_id)
            )
            assert int(count or 0) == 0

        # Redis ABORTING 而 DB 仍 RUNNING：同样不得覆盖 DB 控制位或生成 QUEUED。
        async with open_bypass_session() as db:
            row = await db.get(BatchTask, task_id)
            assert row is not None
            row.status = "PENDING"
            row.control_state = "RUNNING"
            await db.commit()
        await control_store.set_state(task_id, "ABORTING")
        assert await queue_module.request_task_start(task_id) is False
        async with open_bypass_session() as db:
            row = await db.get(BatchTask, task_id)
            assert row is not None
            assert row.status == "PENDING"
            assert row.control_state == "RUNNING"
            assert row.start_requested_at is None
            count = await db.scalar(
                select(func.count())
                .select_from(ExecutionRecord)
                .where(ExecutionRecord.task_id == task_id)
            )
            assert int(count or 0) == 0
    finally:
        if task_id is not None:
            await control_store.clear(task_id)
        await _cleanup_task_tree(task_id, [case_id])


# --------------------------------------------------------------------------- #
# A3-06：finalize_task / scheduler.abort 控制面条件同步
# --------------------------------------------------------------------------- #
async def test_a3_06_finalize_does_not_overwrite_concurrent_aborting_and_abort_aligns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _require_db()
    project = await _project_info()
    marker = uuid.uuid4().hex[:8]
    case_id = await _make_case(project["id"], marker)
    task_id: int | None = None
    try:
        async with open_bypass_session() as db:
            task = BatchTask(
                project_id=project["id"],
                code=f"WP03-A306A-{marker}",
                name=f"WP03 A306A {marker}",
                status="RUNNING",
                control_state="RUNNING",
                case_ids=[case_id],
                total_cases=1,
                concurrency=1,
                repeat_rounds=1,
            )
            db.add(task)
            await db.flush()
            task_id = int(task.id)
            db.add(
                ExecutionRecord(
                    project_id=project["id"],
                    project_stage=project["stage"],
                    trace_uid=str(uuid.uuid4()),
                    task_id=task_id,
                    case_id=case_id,
                    case_version=1,
                    source="BATCH",
                    status="PASSED",
                    pass_flag=True,
                    attempt_no=1,
                    started_at=now(),
                    finished_at=now(),
                )
            )
            await db.commit()
        await control_store.set_state(task_id, "RUNNING")

        original_metrics = queue_module.compute_task_metrics

        async def _metrics_with_concurrent_abort(db: Any, task: Any) -> Any:
            await control_store.set_state(int(task.id), "ABORTING")
            return await original_metrics(db, task)

        monkeypatch.setattr(
            queue_module, "compute_task_metrics", _metrics_with_concurrent_abort
        )
        result = await queue_module.finalize_task(task_id)
        assert result == "COMPLETED"
        assert await control_store.get_state(task_id) == "ABORTING", (
            "finalize_task 不得用 FINISHED 覆盖并发写入的 ABORTING"
        )

        # abort 持 DB 行锁发现任务已终态：把 Redis 对齐为 FINISHED 而非 ABORTING。
        await scheduler.abort(task_id)
        assert await control_store.get_state(task_id) == "FINISHED"
        async with open_bypass_session() as db:
            row = await db.get(BatchTask, task_id)
            assert row is not None
            assert row.status == "COMPLETED"
            assert row.control_state == "FINISHED"
    finally:
        if task_id is not None:
            await control_store.clear(task_id)
        await _cleanup_task_tree(task_id, [case_id])


async def test_a3_06_finalize_db_commit_failure_keeps_concurrent_aborted_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _require_db()
    project = await _project_info()
    marker = uuid.uuid4().hex[:8]
    case_id = await _make_case(project["id"], marker)
    task_id: int | None = None
    try:
        async with open_bypass_session() as db:
            task = BatchTask(
                project_id=project["id"],
                code=f"WP03-A306B-{marker}",
                name=f"WP03 A306B {marker}",
                status="RUNNING",
                control_state="RUNNING",
                case_ids=[case_id],
                total_cases=1,
                concurrency=1,
                repeat_rounds=1,
            )
            db.add(task)
            await db.flush()
            task_id = int(task.id)
            db.add(
                ExecutionRecord(
                    project_id=project["id"],
                    project_stage=project["stage"],
                    trace_uid=str(uuid.uuid4()),
                    task_id=task_id,
                    case_id=case_id,
                    case_version=1,
                    source="BATCH",
                    status="PASSED",
                    pass_flag=True,
                    attempt_no=1,
                    started_at=now(),
                    finished_at=now(),
                )
            )
            await db.commit()
        await control_store.set_state(task_id, "RUNNING")

        original_open = queue_module.open_bypass_session
        original_metrics = queue_module.compute_task_metrics

        class _CommitFailSession:
            def __init__(self, inner: Any) -> None:
                self._inner = inner

            async def commit(self) -> None:
                raise RuntimeError("simulated db commit failure")

            def __getattr__(self, name: str) -> Any:
                return getattr(self._inner, name)

        @contextlib.asynccontextmanager
        async def _open_fail():
            async with original_open() as inner:
                yield _CommitFailSession(inner)

        async def _metrics_concurrent_abort_completed(db: Any, task: Any) -> Any:
            # R1-09：DB-first 顺序下 commit 失败时本次尚未写 Redis 终态；
            # 并发 abort 已完成并写入 ABORTED，禁止反向补偿回旧 RUNNING。
            await control_store.set_state(int(task.id), "ABORTED")
            return await original_metrics(db, task)

        monkeypatch.setattr(queue_module, "open_bypass_session", _open_fail)
        monkeypatch.setattr(
            queue_module, "compute_task_metrics", _metrics_concurrent_abort_completed
        )
        with pytest.raises(RuntimeError, match="simulated db commit failure"):
            await queue_module.finalize_task(task_id)

        async with open_bypass_session() as db:
            row = await db.get(BatchTask, task_id)
            assert row is not None
            assert row.status == "RUNNING"
            assert row.control_state == "RUNNING"
        assert await control_store.get_state(task_id) == "ABORTED", (
            "finalize commit 失败不得把并发完成的 ABORTED 补偿回 RUNNING"
        )
    finally:
        if task_id is not None:
            await control_store.clear(task_id)
        await _cleanup_task_tree(task_id, [case_id])


async def test_a3_06_abort_running_task_writes_db_aborting_then_redis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _require_db()
    project = await _project_info()
    marker = uuid.uuid4().hex[:8]
    case_id = await _make_case(project["id"], marker)
    task_id: int | None = None
    try:
        async with open_bypass_session() as db:
            task = BatchTask(
                project_id=project["id"],
                code=f"WP03-A306C-{marker}",
                name=f"WP03 A306C {marker}",
                status="RUNNING",
                control_state="RUNNING",
                case_ids=[case_id],
                total_cases=1,
                concurrency=1,
            )
            db.add(task)
            await db.flush()
            task_id = int(task.id)
            await db.commit()
        await control_store.set_state(task_id, "RUNNING")
        monkeypatch.setattr(scheduler, "is_running", lambda _tid: True)
        await scheduler.abort(task_id)
        async with open_bypass_session() as db:
            row = await db.get(BatchTask, task_id)
            assert row is not None
            assert row.status == "RUNNING"
            assert row.control_state == "ABORTING"
        assert await control_store.get_state(task_id) == "ABORTING"
    finally:
        if task_id is not None:
            await control_store.clear(task_id)
        await _cleanup_task_tree(task_id, [case_id])


# --------------------------------------------------------------------------- #
# R1-07：终态后损坏 sidecar 不得覆盖 PASS/FAIL；_mark_error 终态保护
# --------------------------------------------------------------------------- #
async def test_r1_07_finalize_corrupt_sidecar_preserves_terminal_and_mark_error_guard(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _require_db()
    monkeypatch.setattr(settings, "trace_storage_dir", str(tmp_path))
    project = await _project_info()
    marker = uuid.uuid4().hex[:8]
    case_id = await _make_case(project["id"], marker)
    execution_id: int | None = None
    try:
        async with open_bypass_session() as db:
            record = ExecutionRecord(
                project_id=project["id"],
                project_stage=project["stage"],
                trace_uid=str(uuid.uuid4()),
                task_id=None,
                case_id=case_id,
                case_version=1,
                source="BATCH",
                status="RUNNING",
                attempt_no=1,
                started_at=now(),
            )
            db.add(record)
            await db.flush()
            execution_id = int(record.id)
            await db.commit()

        with project_context(
            project["id"],
            project["stage"],
            False,
            domain_id=project.get("domain_id"),
        ):
            ref_info = await trace_store.write_turn_payload(
                project_id=project["id"],
                execution_id=execution_id,
                task_id=None,
                turn_index=0,
                payload={"query": "q", "final_answer": "a", "input_source": "STATIC"},
            )
            ref = ref_info.ref
            secrets_path = trace_store._secrets_path(ref, project["id"])
            secrets_path.parent.mkdir(parents=True, exist_ok=True)
            secrets_path.write_text("enc:v1:corrupt-sidecar", encoding="utf-8")
            async with open_bypass_session() as db:
                row = await db.get(ExecutionRecord, execution_id)
                assert row is not None
                row.trace_blob_ref = ref
                await db.commit()

            outcome = RunOutcome(
                status="PASS",
                pass_flag=True,
                total_score=100.0,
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
                SimpleNamespace(
                    simulator_prompt_version=1, judge_prompt_version=1
                ),
                progress=progress,
            )
            assert ok is True
            assert secrets_path.exists(), "损坏 sidecar 必须保守保留，不得被静默删除"
            async with open_bypass_session() as db:
                row = await db.get(ExecutionRecord, execution_id)
                assert row is not None
                assert row.status == "PASS" and row.pass_flag is True
            trace_data = await trace_store.read_execution_trace(
                project_id=project["id"], ref=ref
            )
            telemetry = (trace_data or {}).get("telemetry") or {}
            assert telemetry.get("runtime_secrets_discarded") is not True

            await CaseExecutor()._mark_error(
                execution_id,
                RuntimeError("late error after terminal"),
                progress=_RunProgress(task_id=None, trace_ref=ref),
            )
            async with open_bypass_session() as db:
                row = await db.get(ExecutionRecord, execution_id)
                assert row is not None
                assert row.status == "PASS" and row.pass_flag is True
                assert row.error_message is None
    finally:
        if execution_id is not None:
            async with open_bypass_session() as db:
                await db.execute(
                    delete(FactResult).where(
                        FactResult.execution_id == execution_id
                    )
                )
                await db.execute(
                    delete(JudgeResult).where(
                        JudgeResult.execution_id == execution_id
                    )
                )
                await db.execute(
                    delete(ExecutionRecord).where(
                        ExecutionRecord.id == execution_id
                    )
                )
                await db.execute(delete(TestCase).where(TestCase.id == case_id))
                await db.commit()


# --------------------------------------------------------------------------- #
# R1-08：无本地 worker abort 不得覆盖并发 retry_failed/resume 的 RUNNING
# --------------------------------------------------------------------------- #
async def test_r1_08_abort_no_local_worker_does_not_overwrite_concurrent_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _require_db()
    monkeypatch.setattr(settings, "inline_worker_enabled", False)
    project = await _project_info()
    marker = uuid.uuid4().hex[:8]
    case_id = await _make_case(project["id"], marker)
    task_id: int | None = None
    restarted: list[bool] = []
    try:
        async with open_bypass_session() as db:
            task = BatchTask(
                project_id=project["id"],
                code=f"WP03-R108-{marker}",
                name=f"WP03 R108 {marker}",
                status="RUNNING",
                control_state="RUNNING",
                case_ids=[case_id],
                total_cases=1,
                concurrency=1,
                repeat_rounds=1,
            )
            db.add(task)
            await db.flush()
            task_id = int(task.id)
            db.add(
                ExecutionRecord(
                    project_id=project["id"],
                    project_stage=project["stage"],
                    trace_uid=str(uuid.uuid4()),
                    task_id=task_id,
                    case_id=case_id,
                    case_version=1,
                    source="BATCH",
                    status="FAIL",
                    pass_flag=False,
                    attempt_no=1,
                    started_at=now(),
                    finished_at=now(),
                )
            )
            await db.commit()
        await control_store.set_state(task_id, "RUNNING")

        async def _concurrent_retry(task: Any, metrics: Any = None) -> None:
            restarted.append(
                await queue_module.request_task_start(
                    int(task.id), retry_failed=True
                )
            )

        monkeypatch.setattr(
            scheduler_module, "emit_task_terminal_notification", _concurrent_retry
        )
        assert scheduler.is_running(task_id) is False
        await scheduler.abort(task_id)
        assert restarted == [True]
        assert await control_store.get_state(task_id) == "RUNNING", (
            "abort 提交后不得用迟到的无条件 ABORTED 覆盖并发 retry_failed 的 RUNNING"
        )
        async with open_bypass_session() as db:
            row = await db.get(BatchTask, task_id)
            assert row is not None
            assert row.status == "RUNNING"
            assert row.control_state == "RUNNING"
    finally:
        if task_id is not None:
            await control_store.clear(task_id)
            await _cleanup_task_tree(task_id, [case_id])
        else:
            await _cleanup_task_tree(None, [case_id])


# --------------------------------------------------------------------------- #
# A3-07：Triage SQL 下推（LIMIT/ORDER BY/COUNT/GROUP BY）与过滤等价
# --------------------------------------------------------------------------- #
async def _create_triage_fixture(
    project: dict[str, Any],
    marker: str,
    specs: list[dict[str, Any]],
) -> dict[str, Any]:
    base = datetime.now() - timedelta(hours=1)
    case_ids: list[int] = []
    execution_ids: list[int] = []
    async with open_bypass_session() as db:
        task = BatchTask(
            project_id=project["id"],
            code=f"WP03-TRIAGE-{marker}",
            name=f"WP03 triage {marker}",
            status="COMPLETED",
            control_state="FINISHED",
            case_ids=[],
            total_cases=len(specs),
            finished_cases=len(specs),
            fail_count=len(specs),
            concurrency=1,
            qps_limit=5.0,
            schedule_type="IMMEDIATE",
            schedule_active=False,
            created_by="admin",
            started_at=base - timedelta(minutes=3),
            finished_at=base - timedelta(minutes=2),
        )
        db.add(task)
        await db.flush()
        task_id = int(task.id)
        for index, spec in enumerate(specs):
            case = TestCase(
                project_id=project["id"],
                code=f"WP03-A307-{marker}-{index}",
                name=f"WP03 A307 用例 {index} {marker}",
                case_type="SINGLE",
                status="ACTIVE",
                priority="P1",
                tags=list(spec.get("tags") or []),
                owner=spec.get("owner"),
                current_version=1,
                dedupe_hash=f"wp03-a307-{marker}-{index}",
                expected_answer="ok",
            )
            db.add(case)
            await db.flush()
            case_ids.append(int(case.id))
            execution = ExecutionRecord(
                project_id=project["id"],
                project_stage=project["stage"],
                trace_uid=f"trace-wp03-a307-{marker}-{index}",
                task_id=task_id,
                case_id=int(case.id),
                case_version=1,
                source="BATCH",
                status=spec.get("status", "FAIL"),
                pass_flag=False,
                total_score=spec.get("total_score", 50.0),
                turns_used=1,
                error_kind=spec.get("error_kind"),
                error_message=spec.get("error_message"),
                manual_issue_type=spec.get("manual_issue_type"),
                started_at=base - timedelta(minutes=2, seconds=index),
                finished_at=base - timedelta(minutes=1, seconds=index),
            )
            db.add(execution)
            await db.flush()
            execution_ids.append(int(execution.id))
        task.case_ids = case_ids
        await db.commit()
    return {"task_id": task_id, "case_ids": case_ids, "execution_ids": execution_ids}


async def test_a3_07_triage_items_sql_limit_offset_order_and_aggregations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _require_db()
    project = await _project_info()
    marker = uuid.uuid4().hex[:8]
    fx = await _create_triage_fixture(
        project,
        marker,
        [
            {
                "owner": "admin",
                "tags": ["billing"],
                "status": "ERROR",
                "error_kind": "BUSINESS",
                "error_message": "timeout quota",
                "total_score": 10.0,
            },
            {
                "owner": "ghost-owner",
                "tags": ["ops"],
                "status": "FAIL",
                "error_kind": None,
                "error_message": "plain fail",
                "total_score": 50.0,
            },
            {
                "owner": None,
                "tags": [],
                "status": "ERROR",
                "error_kind": "ENV",
                "error_message": "env boom",
                "total_score": 90.0,
                "manual_issue_type": "UNKNOWN",
            },
            {
                "owner": "admin",
                "tags": [" billing ", "extra"],
                "status": "FAIL",
                "error_kind": "BUSINESS",
                "error_message": "biz downstream",
                "total_score": 40.0,
                "manual_issue_type": "SYSTEM",
            },
            {
                "owner": "admin",
                "tags": ["billing"],
                "status": "ERROR",
                "error_kind": "BUSINESS",
                "error_message": "quota exceeded",
                "total_score": 20.0,
            },
        ],
    )
    task_id = int(fx["task_id"])
    case_ids = list(fx["case_ids"])
    try:
        statements: list[str] = []

        def _before(conn, cursor, statement, parameters, context, executemany) -> None:
            statements.append(" ".join(str(statement).split()))

        async with open_bypass_session() as db:
            task = await db.get(BatchTask, task_id)
            assert task is not None
            event.listen(engine.sync_engine, "before_cursor_execute", _before)
            try:
                items, total = await triage_service.triage_items(
                    db,
                    task,
                    allow_write=False,
                    scope="actionable",
                    page=2,
                    page_size=2,
                )
            finally:
                event.remove(engine.sync_engine, "before_cursor_execute", _before)
            assert total == 5
            assert len(items) == 2
            page_sql = [
                sql for sql in statements
                if "FROM execution_record" in sql and "LIMIT" in sql.upper()
            ]
            assert page_sql, f"triage_items 必须把 LIMIT 下推到 SQL: {statements}"
            assert any("OFFSET" in sql.upper() for sql in page_sql)
            assert any("ORDER BY" in sql.upper() for sql in page_sql)
            assert any(
                "count(" in sql.lower() and "FROM execution_record" in sql
                for sql in statements
            ), "total 计数必须下推 SQL COUNT"
            # 只读虚拟视图（allow_write=False）过滤/排序与管理员物化后保持一致。
            items_admin, total_admin = await triage_service.triage_items(
                db, task, allow_write=True, scope="actionable", page=2, page_size=2
            )
            assert total_admin == total == 5
            assert [int(i.execution.id) for i in items_admin] == [
                int(i.execution.id) for i in items
            ]
            # 过滤条件等价（含 keyword/tag/issue/priority/error_kind/error_code/mine）。
            filtered, filtered_total = await triage_service.triage_items(
                db,
                task,
                allow_write=False,
                scope="actionable",
                keyword="quota;billing",
                tag="billing",
                priority="P0",
                error_kind="BUSINESS",
                error_code="BUSINESS",
                mine=True,
                actor_username="admin",
                page_size=50,
            )
            assert filtered_total == 2
            assert all(item.triage.priority == "P0" for item in filtered)
            assert all(item.triage.assignee == "admin" for item in filtered)
            unknown, unknown_total = await triage_service.triage_items(
                db,
                task,
                allow_write=False,
                scope="actionable",
                issue_type="UNKNOWN",
                page_size=50,
            )
            assert unknown_total == 4
            assert len(unknown) == 4

            # summary / assignees / clusters 全部下推 GROUP BY 聚合。
            agg_statements: list[str] = []

            def _capture_agg(conn, cursor, statement, parameters, context, executemany) -> None:
                agg_statements.append(" ".join(str(statement).split()))

            event.listen(engine.sync_engine, "before_cursor_execute", _capture_agg)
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
            assert summary.total == 5
            assert sum(cluster.total for cluster in clusters) == 5
            admin_bucket = next(
                row for row in assignees if row.username == "admin"
            )
            assert admin_bucket.total == 3
            grouped = [
                sql for sql in agg_statements if "GROUP BY" in sql.upper()
            ]
            assert len(grouped) >= 3, agg_statements
            assert not any(
                sql.lower().startswith("select execution_record.id")
                and "limit" not in sql.lower()
                for sql in agg_statements
            ), "聚合接口不得全量加载 ExecutionRecord ORM 行"
    finally:
        await _cleanup_task_tree(task_id, case_ids)


# --------------------------------------------------------------------------- #
# A3-08：多环境未关闭项计入 BALANCE 负载（复用作用域最新失败子查询）
# --------------------------------------------------------------------------- #
async def test_a3_08_balance_counts_multi_environment_open_triage_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _require_db()
    project = await _project_info()
    marker = uuid.uuid4().hex[:8]
    heavy_user_id: int | None = None
    env_id: int | None = None
    task_id: int | None = None
    case_ids: list[int] = []
    try:
        async with open_bypass_session() as db:
            role = (
                await db.execute(select(SysRole).where(SysRole.code == "PROJECT_OWNER"))
            ).scalar_one()
            heavy_username = f"zz_a308_{marker}"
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
            env = Environment(
                project_id=project["id"],
                code=f"WP03-A308-ENV-{marker}",
                name=f"WP03 A308 环境 {marker}",
                base_url="http://127.0.0.1:8002",
            )
            db.add(env)
            await db.flush()
            env_id = int(env.id)
            await db.commit()

        case1 = await _make_case(project["id"], marker, suffix="1")
        case2 = await _make_case(project["id"], marker, suffix="2")
        case_ids = [case1, case2]
        base = datetime.now() - timedelta(hours=4)
        async with open_bypass_session() as db:
            task = BatchTask(
                project_id=project["id"],
                code=f"WP03-A308-TASK-{marker}",
                name=f"WP03 A308 task {marker}",
                status="COMPLETED",
                control_state="FINISHED",
                case_ids=case_ids,
                total_cases=2,
                finished_cases=2,
                fail_count=2,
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
            # case1：同用例跨环境两条失败（envA 旧、unbound 新），全局最新只会有 unbound。
            env_exec = ExecutionRecord(
                project_id=project["id"],
                project_stage=project["stage"],
                trace_uid=f"trace-wp03-a308-{marker}-env",
                task_id=task_id,
                case_id=case1,
                case_version=1,
                environment_id=env_id,
                source="BATCH",
                status="FAIL",
                pass_flag=False,
                total_score=50.0,
                error_kind="ENV",
                error_message="env old fail",
                started_at=base - timedelta(hours=2),
                finished_at=base - timedelta(hours=2),
            )
            unbound_exec = ExecutionRecord(
                project_id=project["id"],
                project_stage=project["stage"],
                trace_uid=f"trace-wp03-a308-{marker}-unbound",
                task_id=task_id,
                case_id=case1,
                case_version=1,
                environment_id=None,
                source="BATCH",
                status="FAIL",
                pass_flag=False,
                total_score=50.0,
                error_kind="ENV",
                error_message="unbound new fail",
                started_at=base - timedelta(hours=1),
                finished_at=base - timedelta(hours=1),
            )
            target_exec = ExecutionRecord(
                project_id=project["id"],
                project_stage=project["stage"],
                trace_uid=f"trace-wp03-a308-{marker}-target",
                task_id=task_id,
                case_id=case2,
                case_version=1,
                environment_id=None,
                source="BATCH",
                status="FAIL",
                pass_flag=False,
                total_score=50.0,
                error_kind="ENV",
                error_message="target fail",
                started_at=base - timedelta(minutes=30),
                finished_at=base - timedelta(minutes=30),
            )
            db.add_all([env_exec, unbound_exec, target_exec])
            await db.flush()
            env_exec_id, unbound_exec_id, target_exec_id = (
                int(env_exec.id),
                int(unbound_exec.id),
                int(target_exec.id),
            )
            await db.commit()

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
        original_active_members = triage_service._active_members

        async def _only_heavy_and_admin(db: Any, project_id: int) -> dict[str, dict]:
            original = await original_active_members(db, project_id)
            return {
                name: original[name]
                for name in ("admin", heavy_username)
                if name in original
            }

        monkeypatch.setattr(triage_service, "_active_members", _only_heavy_and_admin)
        async with open_bypass_session() as db:
            task = await db.get(BatchTask, task_id)
            assert task is not None
            # 物化 envA 旧失败行与 unbound 新失败行。
            await triage_service.triage_items(
                db,
                task,
                allow_write=True,
                environment_id=env_id,
                scope="actionable",
            )
            await triage_service.triage_items(
                db,
                task,
                allow_write=True,
                environment_id=0,
                scope="actionable",
            )
            await db.execute(
                update(CaseTriage)
                .where(CaseTriage.execution_id == env_exec_id)
                .values(stage="IN_PROGRESS", assignee=heavy_username)
            )
            await db.execute(
                update(CaseTriage)
                .where(CaseTriage.execution_id == unbound_exec_id)
                .values(stage="IN_PROGRESS", assignee="admin")
            )
            await db.execute(
                update(CaseTriage)
                .where(CaseTriage.execution_id == target_exec_id)
                .values(stage="UNASSIGNED", assignee=None)
            )
            await db.commit()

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
            assert bulk.updated == 1
            assert bulk.skipped == 0
            target_row = (
                await db.execute(
                    select(CaseTriage).where(
                        CaseTriage.execution_id == target_exec_id
                    )
                )
            ).scalar_one()
            # R-02 统一作用域：默认读写/BALANCE 按每用例全局最新终态，case1 的 envA
            # 历史失败已被更新的 unbound 失败覆盖，不得计入 heavy 的 OPEN 负载；
            # heavy=0 < admin=1（unbound 最新失败），BALANCE 应选择 heavy。
            assert target_row.assignee == heavy_username, (
                f"BALANCE 误计入跨环境陈旧失败负载，错误分配到 {target_row.assignee}"
            )
    finally:
        if task_id is not None:
            await _cleanup_task_tree(
                task_id,
                case_ids,
                env_ids=[env_id] if env_id else None,
                user_ids=[heavy_user_id] if heavy_user_id else None,
            )
