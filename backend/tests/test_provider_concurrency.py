"""ARCH-008 WP-03：Provider 调用层并发槽位与阶段 B 降级闭环。"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from agent_eval.core import control_store as control_store_module
from agent_eval.core.config import settings
from agent_eval.services.telemetry import scheduler as scheduler_module
from agent_eval.services.telemetry.base import TelemetryCollectResult
from agent_eval.services.telemetry.slot import build_holder, provider_slot


@pytest.fixture()
def local_store(monkeypatch: pytest.MonkeyPatch):
    store = control_store_module.control_store
    monkeypatch.setattr(store, "_redis", None)
    monkeypatch.setattr(store, "_connected", False)
    store._local_slots.clear()
    yield store
    store._local_slots.clear()


@pytest.mark.asyncio
async def test_provider_slot_serializes_same_provider(local_store) -> None:
    async with provider_slot(7, 1, "holder-a", timeout_seconds=3) as first:
        assert first is True
        async with provider_slot(7, 1, "holder-b", timeout_seconds=3) as second:
            assert second is False
        async with provider_slot(
            7, 1, "holder-c", timeout_seconds=3, wait_seconds=0.2
        ) as third:
            assert third is False
    async with provider_slot(7, 1, "holder-d", timeout_seconds=3) as fourth:
        assert fourth is True


@pytest.mark.asyncio
async def test_provider_slot_ttl_is_derived_from_timeout(
    monkeypatch: pytest.MonkeyPatch, local_store
) -> None:
    captured: dict[str, float] = {}

    async def _fake_acquire(scope, key, limit, ttl, holder, **_kwargs):
        captured["ttl"] = float(ttl)
        return True

    monkeypatch.setattr(local_store, "acquire_concurrency_slot", _fake_acquire)
    async with provider_slot(9, 20, "holder", timeout_seconds=100) as acquired:
        assert acquired is True
    assert captured["ttl"] == 230


def test_build_holder_is_globally_unique() -> None:
    a = build_holder("telemetry:worker", 1, 2)
    b = build_holder("telemetry:worker", 1, 2)
    assert a != b
    assert a.startswith("telemetry:worker:1:2:")


@pytest.mark.asyncio
async def test_collect_sync_with_slot_returns_none_when_busy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    @asynccontextmanager
    async def _busy(*_args, **_kwargs):
        yield False

    monkeypatch.setattr(scheduler_module, "provider_slot", _busy)
    provider = SimpleNamespace(id=1, max_concurrency=20)
    result = await scheduler_module._collect_sync_with_slot(
        {"reclaim_count": 0},
        provider,
        execution_id=1,
        stage="DEV",
    )
    assert result is None


@pytest.mark.asyncio
async def test_pending_sync_fallback_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _fake_read(**_kwargs):
        return {"telemetry": {"pending_sync_fallback": True}}

    monkeypatch.setattr(scheduler_module.trace_store, "read_execution_trace", _fake_read)
    assert (
        await scheduler_module._pending_sync_fallback(
            {"project_id": 1, "trace_ref": "p_1/x.json.zst"},
            domain_code=None,
            stage=None,
        )
        is True
    )


@pytest.mark.asyncio
async def test_backfill_respects_configured_concurrency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "telemetry_backfill_concurrency", 3)
    monkeypatch.setattr(
        scheduler_module,
        "_candidates",
        lambda _limit: _candidates_async(),
    )
    active = 0
    peak = 0
    lock = asyncio.Lock()

    async def _fake_process(_candidate):
        nonlocal active, peak
        async with lock:
            active += 1
            peak = max(peak, active)
        await asyncio.sleep(0.01)
        async with lock:
            active -= 1
        return True

    async def _candidates_async():
        return [
            {"execution_id": index, "project_id": 1, "status": "PENDING"}
            for index in range(12)
        ]

    monkeypatch.setattr(scheduler_module, "process_execution", _fake_process)
    processed = await scheduler_module.run_telemetry_backfill(limit=12)
    assert processed == 12
    assert peak <= 3


class _DeferRecord(SimpleNamespace):
    """阶段 B 顺延用例：模拟行锁内读到的执行记录。"""


class _DeferSession:
    def __init__(self, record: _DeferRecord) -> None:
        self.record = record
        self.committed = False

    async def scalar(self, _statement):
        return self.record

    async def get(self, _model, _pk):
        return None

    async def commit(self) -> None:
        self.committed = True


def _fake_open_scoped_session(record: _DeferRecord, sessions: list[_DeferSession]):
    @asynccontextmanager
    async def _ctx(*_args, **_kwargs):
        session = _DeferSession(record)
        sessions.append(session)
        yield session

    return _ctx


@pytest.mark.asyncio
async def test_phase_b_slot_busy_defers_without_consuming_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P3-6：阶段 B 拿不到 Provider 槽位时只顺延 5–15s，不递增 attempts。"""
    record = _DeferRecord(
        reclaim_count=0,
        status="SUCCEEDED",
        telemetry_status="PENDING",
        telemetry_attempts=3,
        telemetry_next_retry_at=None,
    )
    sessions: list[_DeferSession] = []
    monkeypatch.setattr(
        scheduler_module,
        "open_scoped_session",
        _fake_open_scoped_session(record, sessions),
    )
    before = scheduler_module.now()
    deferred = await scheduler_module._defer_without_attempt(
        execution_id=101,
        project_id=1,
        stage="DEV",
        domain_id=None,
        domain_code=None,
        expected_reclaim_count=0,
        expected_status="PENDING",
    )
    assert deferred is True
    assert sessions and sessions[0].committed is True
    assert record.telemetry_attempts == 3
    assert record.telemetry_next_retry_at is not None
    delay = (record.telemetry_next_retry_at - before).total_seconds()
    assert 4.5 <= delay <= 15.5


@pytest.mark.asyncio
async def test_generic_http_pending_fallback_collects_sync_and_enriches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P3-6：GENERIC_HTTP 阶段 A 降级标记在阶段 B 补跑同步采集并收口 ENRICHED。"""
    record = _DeferRecord(
        reclaim_count=0,
        status="SUCCEEDED",
        telemetry_status="PENDING",
        telemetry_attempts=1,
        telemetry_next_retry_at=None,
        task_id=None,
    )
    sessions: list[_DeferSession] = []
    monkeypatch.setattr(
        scheduler_module,
        "open_scoped_session",
        _fake_open_scoped_session(record, sessions),
    )

    async def _fallback_trace(**_kwargs):
        return {"telemetry": {"pending_sync_fallback": True}}

    monkeypatch.setattr(
        scheduler_module.trace_store, "read_execution_trace", _fallback_trace
    )

    @asynccontextmanager
    async def _permit():
        yield

    async def _save_trace(**_kwargs):
        return SimpleNamespace(ref="trace", size_bytes=1)

    async def _delete_secrets(**_kwargs):
        return None

    monkeypatch.setattr(scheduler_module.trace_store, "write_permit", _permit)
    monkeypatch.setattr(
        scheduler_module.trace_store, "save_execution_trace", _save_trace
    )
    monkeypatch.setattr(
        scheduler_module.trace_store, "delete_execution_secrets", _delete_secrets
    )

    collected: list[int] = []

    async def _collect_sync(provider, _context, **_kwargs):
        collected.append(int(provider.id))
        return TelemetryCollectResult.complete()

    monkeypatch.setattr(
        scheduler_module.telemetry_runner, "collect_session_sync", _collect_sync
    )

    @asynccontextmanager
    async def _acquired(*_args, **_kwargs):
        yield True

    monkeypatch.setattr(scheduler_module, "provider_slot", _acquired)

    provider = SimpleNamespace(
        id=9,
        is_active=True,
        provider_type="GENERIC_HTTP",
        collector_config={},
        max_concurrency=20,
        sync_timeout_seconds=3,
    )
    snapshot = {
        "project_id": 1,
        "provider": provider,
        "binding": {"async_enabled": True},
        "trace_ref": "p_1/x.json.zst",
        "turns": [SimpleNamespace(session_id=None)],
        "reclaim_count": 0,
    }
    candidate = {
        "execution_id": 202,
        "project_id": 1,
        "stage": "DEV",
        "domain_id": None,
        "domain_code": None,
        "reclaim_count": 0,
        # 阶段 B 候选的 status 是 telemetry_status，与执行终态无关。
        "status": "PENDING",
        "attempts": 1,
    }
    processed = await scheduler_module._process_execution_snapshot(
        candidate, snapshot
    )
    assert processed is True
    assert collected == [9]
    assert record.telemetry_status == "ENRICHED"
    assert record.telemetry_attempts == 2
    assert record.telemetry_next_retry_at is None
