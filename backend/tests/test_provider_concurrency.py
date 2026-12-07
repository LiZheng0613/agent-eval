"""ARCH-008 WP-03：Provider 调用层并发槽位与阶段 B 降级闭环。"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from agent_eval.core import control_store as control_store_module
from agent_eval.core.config import settings
from agent_eval.services.telemetry import scheduler as scheduler_module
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
