"""R2-WP-05：Trace 解压上限与写入优化、批量导出并发水合、任务列表载荷瘦身。

覆盖 FINAL-25 / FINAL-26（残余）/ FINAL-20（残余）。
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import os
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
import zstandard as zstd

from agent_eval.api.v1.serializers import task_to_out
from agent_eval.core.config import settings
from agent_eval.models.execution import ExecutionRecord
from agent_eval.models.task import BatchTask
from agent_eval.services.storage import hydrate as hydrate_module
from agent_eval.services.storage.hydrate import hydrate_execution_records
from agent_eval.services.storage.trace_store import TraceStorageError, trace_store

pytestmark = pytest.mark.asyncio

REPO_ROOT = Path(__file__).resolve().parents[2]


def _payload(size: int = 100) -> dict[str, Any]:
    return {"request_payload": {"body": {"query": "q" * size}}, "generated_sql": "SELECT 1"}


# ---------------------------------------------------------------------- #
# FINAL-25：读取解压硬上限
# ---------------------------------------------------------------------- #
async def test_read_aborts_when_decompressed_size_exceeds_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    ref = await trace_store.write_turn_payload(
        project_id=4101, execution_id=1, task_id=None, turn_index=1, payload=_payload(20_000)
    )
    # 默认 64MB 上限下正常读取
    data = await trace_store.read_execution_trace(project_id=4101, ref=ref.ref)
    assert data is not None and "turns" in data

    monkeypatch.setattr(settings, "trace_max_decompressed_bytes", 1024)
    with pytest.raises(TraceStorageError, match="上限"):
        await trace_store.read_execution_trace(project_id=4101, ref=ref.ref)


async def test_zstd_bomb_is_rejected_by_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """高压缩比 bomb（2MB 零字节压成几百字节）在 1MB 上限下被拒绝。"""
    ref = await trace_store.write_turn_payload(
        project_id=4102, execution_id=2, task_id=None, turn_index=1, payload=_payload()
    )
    path = trace_store.root / ref.ref
    bomb = zstd.ZstdCompressor(level=19).compress(b"0" * (2 * 1024 * 1024))
    assert len(bomb) < 4096
    path.write_bytes(bomb)
    monkeypatch.setattr(settings, "trace_max_decompressed_bytes", 1024 * 1024)
    with pytest.raises(TraceStorageError, match="解压后超过上限"):
        await trace_store.read_execution_trace(project_id=4102, ref=ref.ref)


def test_trace_max_decompressed_bytes_default_is_64mb() -> None:
    assert Settings_default_limit() == 64 * 1024 * 1024


def Settings_default_limit() -> int:
    from agent_eval.core.config import Settings

    return Settings.model_fields["trace_max_decompressed_bytes"].default  # type: ignore[attr-defined]


# ---------------------------------------------------------------------- #
# FINAL-25：写入优化（journal 追加 + 压实），100% 兼容单文件读取
# ---------------------------------------------------------------------- #
def _file_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


async def test_turn_writes_append_journal_without_rewriting_main() -> None:
    project_id, execution_id = 4201, 10
    ref = await trace_store.save_execution_trace(
        project_id=project_id,
        execution_id=execution_id,
        task_id=None,
        payload={"case_snapshot": {"code": "CASE-J"}},
        merge=False,
    )
    main_path = trace_store.root / ref.ref
    before = _file_digest(main_path)
    for turn in (1, 2, 3):
        await trace_store.write_turn_payload(
            project_id=project_id,
            execution_id=execution_id,
            task_id=None,
            turn_index=turn,
            payload={"query": f"第{turn}轮"},
            trace_ref=ref.ref,
        )
    journal = trace_store._journal_path(main_path)
    assert journal.exists(), "后续轮次应追加到 journal"
    assert _file_digest(main_path) == before, "追加轮次不得重写主文件"

    # 读取自动合并主文件 + journal
    data = await trace_store.read_execution_trace(project_id=project_id, ref=ref.ref)
    assert data is not None
    assert data["case_snapshot"] == {"code": "CASE-J"}
    assert set(data["turns"]) == {"1", "2", "3"}
    assert data["turns"]["3"]["query"] == "第3轮"

    # 执行级 merge 写入压实：journal 合并回主文件后被删除
    await trace_store.append_or_save_execution_trace(
        project_id=project_id,
        execution_id=execution_id,
        task_id=None,
        trace_ref=ref.ref,
        payload={"status": "PASS", "turns": {}},
    )
    assert not journal.exists()
    data = await trace_store.read_execution_trace(project_id=project_id, ref=ref.ref)
    assert data is not None and data["status"] == "PASS"
    assert set(data["turns"]) == {"1", "2", "3"}


async def test_first_turn_goes_to_main_file_keeping_single_file_layout() -> None:
    ref = await trace_store.write_turn_payload(
        project_id=4202, execution_id=11, task_id=1, turn_index=1, payload=_payload()
    )
    main_path = trace_store.root / ref.ref
    assert main_path.exists()
    assert not trace_store._journal_path(main_path).exists()
    assert await trace_store.count_expired(project_id=4202, cutoff=datetime.now()) == 1


async def test_journal_same_turn_overrides_main_and_truncated_tail_ignored() -> None:
    project_id, execution_id = 4203, 12
    ref = await trace_store.write_turn_payload(
        project_id=project_id, execution_id=execution_id, task_id=None, turn_index=1, payload={"v": "main"}
    )
    main_path = trace_store.root / ref.ref
    await trace_store.write_turn_payload(
        project_id=project_id, execution_id=execution_id, task_id=None, turn_index=1,
        payload={"v": "journal-updated"}, trace_ref=ref.ref,
    )
    await trace_store.write_turn_payload(
        project_id=project_id, execution_id=execution_id, task_id=None, turn_index=2,
        payload={"v": "second"}, trace_ref=ref.ref,
    )
    journal = trace_store._journal_path(main_path)
    raw = journal.read_bytes()
    journal.write_bytes(raw[:-3])  # 模拟进程中途崩溃：最后一帧不完整
    data = await trace_store.read_execution_trace(project_id=project_id, ref=ref.ref)
    assert data is not None
    assert data["turns"]["1"]["v"] == "journal-updated", "journal 覆盖主文件同一轮次"
    assert "2" not in data["turns"], "不完整的尾帧被忽略"


async def test_legacy_single_file_trace_remains_readable() -> None:
    """存量单文件 .json.zst（无 journal）零迁移可读。"""
    ref = trace_store.build_ref(project_id=4204, execution_id=13, task_id=None)
    path = trace_store.root / ref
    path.parent.mkdir(parents=True, exist_ok=True)
    legacy = {
        "schema": "agent-eval/execution-trace",
        "schema_version": 1,
        "project_id": 4204,
        "execution_id": 13,
        "case_snapshot": {"code": "LEGACY"},
        "turns": {"1": {"generated_sql": "SELECT legacy"}, "2": {"generated_sql": "SELECT 2"}},
    }
    raw = json.dumps(legacy, ensure_ascii=False).encode("utf-8")
    path.write_bytes(zstd.ZstdCompressor().compress(raw))
    data = await trace_store.read_execution_trace(project_id=4204, ref=ref)
    assert data == legacy


async def test_delete_execution_trace_removes_journal_too() -> None:
    project_id, execution_id = 4205, 14
    ref = await trace_store.write_turn_payload(
        project_id=project_id, execution_id=execution_id, task_id=None, turn_index=1, payload=_payload()
    )
    await trace_store.write_turn_payload(
        project_id=project_id, execution_id=execution_id, task_id=None, turn_index=2, payload=_payload(),
        trace_ref=ref.ref,
    )
    main_path = trace_store.root / ref.ref
    journal = trace_store._journal_path(main_path)
    assert main_path.exists() and journal.exists()
    assert await trace_store.delete_execution_trace(project_id=project_id, ref=ref.ref) is True
    assert not main_path.exists() and not journal.exists()


async def test_journal_files_are_covered_by_ttl_cleanup() -> None:
    project_id = 4206
    ref = await trace_store.save_execution_trace(
        project_id=project_id, execution_id=15, task_id=None, payload={"a": 1}, merge=False
    )
    await trace_store.write_turn_payload(
        project_id=project_id, execution_id=15, task_id=None, turn_index=1, payload=_payload(),
        trace_ref=ref.ref,
    )
    main_path = trace_store.root / ref.ref
    journal = trace_store._journal_path(main_path)
    old = time.time() - 40 * 24 * 3600
    for path in (main_path, journal):
        os.utime(path, (old, old))
    # R3 m-08：journal 与主文件属同一份轨迹，统计不得重复计数
    assert await trace_store.count_expired(project_id=project_id, cutoff=datetime.now()) == 1
    assert await trace_store.delete_expired(project_id=project_id, cutoff=datetime.now()) == 1
    assert not main_path.exists() and not journal.exists(), "删除主文件时 journal 必须一并清理"


async def test_newer_journal_is_removed_with_expired_main() -> None:
    """journal mtime 比主文件新时，主文件过期清理仍须删除 journal，杜绝孤儿残留。"""
    project_id = 4208
    ref = await trace_store.save_execution_trace(
        project_id=project_id, execution_id=17, task_id=None, payload={"a": 1}, merge=False
    )
    await trace_store.write_turn_payload(
        project_id=project_id, execution_id=17, task_id=None, turn_index=1, payload=_payload(),
        trace_ref=ref.ref,
    )
    main_path = trace_store.root / ref.ref
    journal = trace_store._journal_path(main_path)
    old = time.time() - 40 * 24 * 3600
    os.utime(main_path, (old, old))
    os.utime(journal, None)  # journal 保持最新 mtime
    assert await trace_store.count_expired(project_id=project_id, cutoff=datetime.now()) == 1
    assert await trace_store.delete_expired(project_id=project_id, cutoff=datetime.now()) == 1
    assert not main_path.exists() and not journal.exists()


async def test_orphan_journal_without_main_is_cleaned() -> None:
    """主文件已不存在的历史孤儿 journal：清理时直接删除，不再残留。"""
    project_id = 4209
    ref = await trace_store.save_execution_trace(
        project_id=project_id, execution_id=18, task_id=None, payload={"a": 1}, merge=False
    )
    await trace_store.write_turn_payload(
        project_id=project_id, execution_id=18, task_id=None, turn_index=1, payload=_payload(),
        trace_ref=ref.ref,
    )
    main_path = trace_store.root / ref.ref
    journal = trace_store._journal_path(main_path)
    main_path.unlink()
    assert journal.exists()
    await trace_store.delete_expired(project_id=project_id, cutoff=datetime.now())
    assert not journal.exists()


async def test_hydrate_reads_journal_turns() -> None:
    project_id, execution_id = 4207, 16
    await trace_store.save_execution_trace(
        project_id=project_id, execution_id=execution_id, task_id=None, payload={"case_snapshot": {"code": "X"}},
        merge=False,
    )
    ref = await trace_store.write_turn_payload(
        project_id=project_id, execution_id=execution_id, task_id=None, turn_index=1,
        payload={"generated_sql": "SELECT journal"}, trace_ref=None,
    )
    # write_turn_payload 在主文件已存在时走 journal：ref 由 trace_ref 或 build_ref 决定
    record = ExecutionRecord(
        project_id=project_id, trace_uid=str(uuid.uuid4()), case_id=1, case_version=1,
        case_snapshot=None, trace_blob_ref=ref.ref, status="PASS", started_at=datetime.now(),
    )
    hydrated = await hydrate_module.hydrate_execution_detail(None, record)  # type: ignore[arg-type]
    assert hydrated.case_snapshot == {"code": "X"}
    assert hydrated.trace_expired is False


# ---------------------------------------------------------------------- #
# FINAL-26（残余）：批量导出并发水合
# ---------------------------------------------------------------------- #
class _ConcurrencySpy:
    def __init__(self, delay: float = 0.03) -> None:
        self.delay = delay
        self.in_flight = 0
        self.max_in_flight = 0
        self.reads = 0

    async def read_execution_trace(self, **kwargs: Any) -> dict[str, Any] | None:
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            await asyncio.sleep(self.delay)
            self.reads += 1
            return {"turns": {}, "case_snapshot": {"code": "spy"}}
        finally:
            self.in_flight -= 1


def _record(project_id: int, ref: str) -> ExecutionRecord:
    return ExecutionRecord(
        project_id=project_id,
        trace_uid=str(uuid.uuid4()),
        case_id=1,
        case_version=1,
        case_snapshot=None,
        trace_blob_ref=ref,
        status="PASS",
        started_at=datetime.now(),
    )


async def test_hydrate_execution_records_reads_distinct_refs_concurrently(monkeypatch: pytest.MonkeyPatch) -> None:
    spy = _ConcurrencySpy()
    monkeypatch.setattr(hydrate_module.trace_store, "read_execution_trace", spy.read_execution_trace)
    records = [_record(1, f"p_1/2026-12/t_adhoc/exec_{index}.json.zst") for index in range(5)]
    await hydrate_execution_records(None, records)  # type: ignore[arg-type]
    assert spy.reads == 5
    assert spy.max_in_flight == 5, "不同轨迹文件应并发读取"
    assert all(record.case_snapshot == {"code": "spy"} for record in records)
    assert all(record.trace_expired is False for record in records)


async def test_hydrate_execution_records_respects_semaphore_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hydrate_module, "HYDRATE_CONCURRENCY", 3)
    spy = _ConcurrencySpy()
    monkeypatch.setattr(hydrate_module.trace_store, "read_execution_trace", spy.read_execution_trace)
    records = [_record(1, f"p_1/2026-12/t_adhoc/exec_{index}.json.zst") for index in range(10)]
    await hydrate_execution_records(None, records)  # type: ignore[arg-type]
    assert spy.reads == 10
    assert spy.max_in_flight <= 3
    assert spy.max_in_flight > 1


async def test_hydrate_execution_records_dedupes_same_ref(monkeypatch: pytest.MonkeyPatch) -> None:
    spy = _ConcurrencySpy(delay=0)
    monkeypatch.setattr(hydrate_module.trace_store, "read_execution_trace", spy.read_execution_trace)
    records = [_record(1, "p_1/2026-12/t_adhoc/exec_7.json.zst") for _ in range(4)]
    await hydrate_execution_records(None, records)  # type: ignore[arg-type]
    assert spy.reads == 1


# ---------------------------------------------------------------------- #
# FINAL-20（残余）：任务列表载荷瘦身
# ---------------------------------------------------------------------- #
def _task(**overrides: Any) -> BatchTask:
    base = {
        "id": 1,
        "code": "T-1",
        "name": "瘦身任务",
        "status": "COMPLETED",
        "control_state": "FINISHED",
        "case_ids": list(range(1, 2001)),
        "total_cases": 2000,
        "finished_cases": 2000,
        "pass_count": 2000,
        "fail_count": 0,
        "error_count": 0,
        "max_turns_count": 0,
        "concurrency": 3,
        "qps_limit": 5.0,
        "retry_on_env_error": True,
        "max_env_retries": 2,
        "retry_backoff_seconds": 3.0,
        "schedule_type": "IMMEDIATE",
        "schedule_active": True,
        "created_by": "tester",
        "created_at": datetime.now(),
        # 以下列的 ORM 默认值只在 INSERT 时生效，离线构造需显式给出
        "task_role": "RUN",
        "retry_on_error": True,
        "max_error_retries": 2,
        "enable_self_check": False,
        "repeat_rounds": 1,
        "round_index": 1,
    }
    base.update(overrides)
    return BatchTask(**base)


def test_task_to_out_omits_case_ids_for_list_but_keeps_total() -> None:
    task = _task()
    slim = task_to_out(task, include_case_ids=False)
    assert slim.case_ids == []
    assert slim.total_cases == 2000
    assert slim.id == 1 and slim.status == "COMPLETED"
    # 默认（详情 / 创建响应）仍完整返回
    full = task_to_out(task)
    assert full.case_ids == list(range(1, 2001))
    assert len(slim.model_dump_json()) < len(full.model_dump_json()) / 5


def test_list_tasks_exposes_include_case_ids_defaulting_false() -> None:
    from agent_eval.api.v1.tasks import list_tasks

    param = inspect.signature(list_tasks).parameters["include_case_ids"]
    default = param.default
    assert getattr(default, "default", None) is False
    detail = inspect.signature(task_to_out).parameters["include_case_ids"]
    assert detail.default is True


def test_frontend_copy_fetches_task_detail_instead_of_list_case_ids() -> None:
    source = (REPO_ROOT / "frontend" / "src" / "views" / "TasksView.vue").read_text(encoding="utf-8")
    assert "await api.tasks.get(task.id)" in source
    assert "copySource.value = task\n" not in source
    api_source = (REPO_ROOT / "frontend" / "src" / "api" / "index.ts").read_text(encoding="utf-8")
    assert "include_case_ids?: boolean" in api_source


async def test_delete_execution_trace_removes_secrets_bypass_file() -> None:
    """P3：删除单份执行轨迹时同步清理同级 .secrets.enc 旁路文件。"""
    project_id, execution_id = 4210, 20
    ref = await trace_store.write_turn_payload(
        project_id=project_id,
        execution_id=execution_id,
        task_id=None,
        turn_index=1,
        payload=_payload(),
    )
    await trace_store.write_execution_secrets(
        project_id=project_id, ref=ref.ref, values={"RUNTIME-DELETE-SECRET"}
    )
    main_path = trace_store.root / ref.ref
    secrets_path = trace_store._secrets_path(ref.ref, project_id)
    assert main_path.exists() and secrets_path.exists()
    assert (
        await trace_store.delete_execution_trace(project_id=project_id, ref=ref.ref)
        is True
    )
    assert not main_path.exists()
    assert not secrets_path.exists()


async def test_reset_execution_trace_removes_secrets_bypass_file() -> None:
    """P3：接管清场 reset 时同步清理 .secrets.enc（含 trace_ref 缺失的扫描路径）。"""
    project_id, execution_id = 4211, 21
    ref = await trace_store.write_turn_payload(
        project_id=project_id,
        execution_id=execution_id,
        task_id=None,
        turn_index=1,
        payload=_payload(),
    )
    await trace_store.write_execution_secrets(
        project_id=project_id, ref=ref.ref, values={"RUNTIME-RESET-SECRET"}
    )
    main_path = trace_store.root / ref.ref
    secrets_path = trace_store._secrets_path(ref.ref, project_id)
    assert main_path.exists() and secrets_path.exists()

    removed = await trace_store.reset_execution_trace(
        project_id=project_id,
        execution_id=execution_id,
        trace_ref=ref.ref,
    )
    assert removed >= 1
    assert not main_path.exists()
    assert not secrets_path.exists()

    # trace_ref 缺失时按项目扫描也必须覆盖旁路文件
    ref2 = await trace_store.write_turn_payload(
        project_id=project_id,
        execution_id=execution_id,
        task_id=None,
        turn_index=2,
        payload=_payload(),
    )
    await trace_store.write_execution_secrets(
        project_id=project_id, ref=ref2.ref, values={"RUNTIME-RESET-SECRET-2"}
    )
    main2 = trace_store.root / ref2.ref
    secrets2 = trace_store._secrets_path(ref2.ref, project_id)
    assert main2.exists() and secrets2.exists()
    await trace_store.reset_execution_trace(
        project_id=project_id, execution_id=execution_id, trace_ref=None
    )
    assert not main2.exists()
    assert not secrets2.exists()


async def test_expired_cleanup_counts_and_removes_secrets_bypass_file() -> None:
    """P3：TTL 统计与清理口径一致（.secrets.enc 也计数并删除）。"""
    project_id, execution_id = 4212, 22
    ref = await trace_store.write_turn_payload(
        project_id=project_id,
        execution_id=execution_id,
        task_id=None,
        turn_index=1,
        payload=_payload(),
    )
    await trace_store.write_execution_secrets(
        project_id=project_id, ref=ref.ref, values={"RUNTIME-TTL-SECRET"}
    )
    main_path = trace_store.root / ref.ref
    secrets_path = trace_store._secrets_path(ref.ref, project_id)
    old = time.time() - 40 * 24 * 3600
    for path in (main_path, secrets_path):
        os.utime(path, (old, old))
    assert (
        await trace_store.count_expired(
            project_id=project_id, cutoff=datetime.now()
        )
        == 2
    )
    removed = await trace_store.delete_expired(
        project_id=project_id, cutoff=datetime.now()
    )
    assert removed == 2
    assert not main_path.exists()
    assert not secrets_path.exists()
