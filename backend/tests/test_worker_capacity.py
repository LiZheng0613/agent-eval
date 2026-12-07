"""ARCH-008 WP-04：Worker 容量自动推导与可观测。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent_eval.api.v1 import ops as ops_module
from agent_eval.core import control_store as control_store_module
from agent_eval.core.config import settings
from agent_eval.services.engine import capacity as capacity_module
from agent_eval.services.engine.capacity import (
    capacity_pool_warning,
    detect_cgroup_memory_limit_mb,
    resolve_worker_capacity,
)
from agent_eval.services.engine.queue import WorkerRunner


def _patch_capacity(
    monkeypatch: pytest.MonkeyPatch,
    *,
    mode: str = "auto",
    max_concurrency: int = 500,
    fallback: int = 20,
    min_concurrency: int = 10,
    memory_limit_mb: int | None = None,
    fd_limit: int = 65535,
) -> None:
    monkeypatch.setattr(settings, "worker_capacity_mode", mode)
    monkeypatch.setattr(settings, "worker_max_concurrency", max_concurrency)
    monkeypatch.setattr(settings, "worker_fallback_concurrency", fallback)
    monkeypatch.setattr(settings, "worker_min_concurrency", min_concurrency)
    monkeypatch.setattr(settings, "worker_memory_headroom_mb", 512)
    monkeypatch.setattr(settings, "worker_per_case_memory_mb", 8)
    monkeypatch.setattr(settings, "worker_sockets_per_case", 2)
    monkeypatch.setattr(
        capacity_module,
        "detect_cgroup_memory_limit_mb",
        lambda: (
            (memory_limit_mb, "cgroup_v2")
            if memory_limit_mb is not None
            else (None, None)
        ),
    )
    monkeypatch.setattr(capacity_module, "detect_fd_limit", lambda: fd_limit)


def test_detect_cgroup_v2_numeric_and_max(tmp_path) -> None:
    numeric = tmp_path / "memory.max"
    numeric.write_text(str(4 * 1024 * 1024 * 1024), encoding="ascii")
    assert detect_cgroup_memory_limit_mb(v2_path=str(numeric)) == (4096, "cgroup_v2")

    unlimited = tmp_path / "memory.max.unlimited"
    unlimited.write_text("max", encoding="ascii")
    v1_missing = tmp_path / "missing"
    assert detect_cgroup_memory_limit_mb(
        v2_path=str(unlimited), v1_path=str(v1_missing)
    ) == (None, None)


def test_detect_cgroup_v1_huge_value_is_unlimited(tmp_path) -> None:
    v1 = tmp_path / "limit_in_bytes"
    v1.write_text(str(1 << 62), encoding="ascii")
    assert detect_cgroup_memory_limit_mb(
        v2_path=str(tmp_path / "missing"), v1_path=str(v1)
    ) == (None, None)


def test_resolve_worker_capacity_fixed_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_capacity(monkeypatch, mode="fixed", max_concurrency=37)
    result = resolve_worker_capacity()
    assert result.effective_capacity == 37
    assert result.capacity_source == "fixed"
    assert result.max_concurrency == 37


def test_resolve_worker_capacity_fallback_without_cgroup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_capacity(monkeypatch, mode="auto", fallback=20, memory_limit_mb=None)
    result = resolve_worker_capacity()
    assert result.effective_capacity == 20
    assert result.capacity_source == "fallback"


def test_resolve_worker_capacity_auto_from_cgroup(monkeypatch: pytest.MonkeyPatch) -> None:
    # 4096MB - 512MB headroom = 3584MB / 8MB = 448；nofile 不是瓶颈。
    _patch_capacity(monkeypatch, mode="auto", memory_limit_mb=4096)
    result = resolve_worker_capacity()
    assert result.capacity_source == "cgroup_v2"
    assert result.memory_limit_mb == 4096
    assert result.effective_capacity == 448


def test_resolve_worker_capacity_hard_max_wins_when_below_min(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_capacity(
        monkeypatch,
        mode="auto",
        max_concurrency=5,
        min_concurrency=10,
        memory_limit_mb=4096,
    )
    result = resolve_worker_capacity()
    assert result.effective_capacity == 5


def test_capacity_pool_warning_triggered(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_capacity(monkeypatch, mode="fixed", max_concurrency=500)
    monkeypatch.setattr(settings, "postgres_pool_size", 4)
    monkeypatch.setattr(settings, "postgres_max_overflow", 4)
    result = resolve_worker_capacity()
    assert capacity_pool_warning(result) is not None


def test_worker_runner_constructor_caps_capacity_at_hard_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P3-2：构造器必须把显式容量再次封顶到 WORKER_MAX_CONCURRENCY。"""
    monkeypatch.setattr(settings, "worker_max_concurrency", 10)
    capped = WorkerRunner(
        worker_id="capacity-capped",
        register=False,
        effective_capacity=999,
    )
    assert capped.hard_max_concurrency == 10
    assert capped.max_concurrency == 10
    # 既有小值调用保持完全兼容。
    small = WorkerRunner(
        worker_id="capacity-small", register=False, max_concurrency=2
    )
    assert small.max_concurrency == 2


def test_worker_registry_payload_exposes_capacity_fields() -> None:
    runner = WorkerRunner(
        worker_id="capacity-worker",
        register=False,
        effective_capacity=123,
        capacity_source="cgroup_v2",
        memory_limit_mb=2048,
        per_case_memory_mb=8,
        db_pool_size=12,
    )
    payload = runner._registry_payload("ACTIVE")
    assert payload["effective_capacity"] == 123
    assert payload["max_concurrency"] == settings.worker_max_concurrency
    assert payload["capacity_source"] == "cgroup_v2"
    assert payload["memory_limit_mb"] == 2048
    assert payload["per_case_memory_mb"] == 8
    assert payload["db_pool_size"] == 12
    assert "trace_write_inflight" in payload
    assert "trace_write_wait_ms_avg" in payload


@pytest.mark.asyncio
async def test_ops_workers_totals(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("pytest_asyncio")
    async def _fake_list_workers():
        return [
            {
                "worker_id": "w1",
                "status": "ACTIVE",
                "stage": "QA",
                "effective_capacity": "100",
                "in_flight": "30",
                "max_concurrency": "500",
                "capacity_source": "cgroup_v2",
            },
            {
                "worker_id": "w2",
                "status": "ACTIVE",
                "stage": "QA",
                "effective_capacity": "50",
                "in_flight": "20",
            },
            {
                "worker_id": "w3",
                "status": "DRAINING",
                "stage": "DEV",
                "effective_capacity": "80",
                "in_flight": "5",
            },
        ]

    monkeypatch.setattr(
        control_store_module.control_store, "list_workers", _fake_list_workers
    )
    payload = await ops_module.list_workers(user=SimpleNamespace())
    assert payload["total_capacity"] == 150
    assert payload["total_in_flight"] == 50
    by_id = {item["worker_id"]: item for item in payload["items"]}
    assert by_id["w1"]["capacity_source"] == "cgroup_v2"
