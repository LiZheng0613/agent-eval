"""ARCH-008 WP-04：Trace 写盘独立线程池与许可限流。"""

from __future__ import annotations

import asyncio
import json

import pytest

from agent_eval.core.config import settings
from agent_eval.core.context import current_secret_values_var
from agent_eval.services.storage import trace_store as trace_module
from agent_eval.services.storage.trace_store import TraceFileStore, trace_store


@pytest.mark.asyncio
async def test_write_permit_limits_concurrency(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "trace_write_concurrency", 3)
    trace_module.reset_trace_metrics_for_tests()
    active = 0
    peak = 0
    lock = asyncio.Lock()

    async def _worker() -> None:
        nonlocal active, peak
        async with trace_store.write_permit():
            async with lock:
                active += 1
                peak = max(peak, active)
            await asyncio.sleep(0.01)
            async with lock:
                active -= 1

    await asyncio.gather(*(_worker() for _ in range(30)))
    assert peak <= 3
    metrics = trace_module.trace_write_metrics()
    assert metrics["total"] >= 30
    assert metrics["inflight"] == 0


@pytest.mark.asyncio
async def test_non_nested_append_delegates_without_deadlock(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setattr(settings, "trace_storage_dir", str(tmp_path))
    monkeypatch.setattr(settings, "trace_write_concurrency", 2)
    ref = await trace_store.append_or_save_execution_trace(
        project_id=1,
        execution_id=999,
        task_id=None,
        payload={"case_snapshot": {"query": "delegate"}},
    )
    assert ref.ref.endswith(".json.zst")
    assert TraceFileStore.write_permit is not None


@pytest.mark.asyncio
async def test_dedicated_write_executor_thread_prefix(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setattr(settings, "trace_storage_dir", str(tmp_path))
    monkeypatch.setattr(settings, "trace_write_concurrency", 2)
    executor = trace_module._write_executor()
    assert executor._thread_name_prefix == "trace-write"
    ref = await trace_store.write_turn_payload(
        project_id=1,
        execution_id=1000,
        task_id=None,
        turn_index=1,
        payload={"final_answer": "ok"},
    )
    assert ref.ref.endswith(".json.zst")


@pytest.mark.asyncio
async def test_context_secrets_are_visible_in_write_thread(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """独立线程池必须复制 ContextVar，运行期密钥才能在写盘线程内脱敏。"""
    monkeypatch.setattr(settings, "trace_storage_dir", str(tmp_path))
    secret = "RUNTIME-SECRET-ARCH008"
    token = current_secret_values_var.set(frozenset({secret}))
    try:
        saved = await trace_store.save_execution_trace(
            project_id=1,
            execution_id=1001,
            task_id=None,
            payload={"note": f"echo {secret}"},
            merge=False,
        )
    finally:
        current_secret_values_var.reset(token)
    data = await trace_store.read_execution_trace(
        project_id=1,
        ref=saved.ref,
    )
    dumped = json.dumps(data, ensure_ascii=False)
    assert secret not in dumped
