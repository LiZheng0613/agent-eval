"""调试入口并发槽位：复用项目 / 环境综合治理配额，Valkey 故障 fail-open。"""

from __future__ import annotations

import asyncio

import pytest

from agent_eval.core import control_store as control_store_module
from agent_eval.services.engine import debug_slot as debug_slot_module
from agent_eval.services.engine.debug_slot import (
    build_debug_holder,
    debug_concurrency_slots,
)


@pytest.fixture()
def local_store(monkeypatch: pytest.MonkeyPatch):
    store = control_store_module.control_store
    monkeypatch.setattr(store, "_redis", None)
    monkeypatch.setattr(store, "_connected", False)
    store._local_slots.clear()
    yield store
    store._local_slots.clear()


@pytest.fixture()
def db_counts(monkeypatch: pytest.MonkeyPatch):
    """绕开 PostgreSQL：项目上限与 RUNNING 计数按用例注入。"""
    state = {"project_limit": 5, "running": {}}

    async def _project_limit(project_id: int) -> int:
        return int(state["project_limit"])

    async def _db_running_count(column, key: int) -> int:
        return int(state["running"].get(key, 0))

    monkeypatch.setattr(debug_slot_module, "_project_limit", _project_limit)
    monkeypatch.setattr(debug_slot_module, "_db_running_count", _db_running_count)
    return state


def _slot_members(store, scope: str, key: int) -> dict:
    return store._local_slots.get(store._slot_key(scope, key), {})


@pytest.mark.asyncio
async def test_debug_slots_grant_and_release_project_and_env(local_store, db_counts) -> None:
    async with debug_concurrency_slots(
        project_id=11,
        environment_id=22,
        environment_limit=3,
        holder="debug:1:aaa",
        ttl_seconds=30,
    ) as acquired:
        assert acquired is True
        assert "debug:1:aaa" in _slot_members(local_store, "project", 11)
        assert "debug:1:aaa" in _slot_members(local_store, "environment", 22)
    # 退出后两个作用域的槽位都必须归还，不能泄漏
    assert "debug:1:aaa" not in _slot_members(local_store, "project", 11)
    assert "debug:1:aaa" not in _slot_members(local_store, "environment", 22)


@pytest.mark.asyncio
async def test_debug_slots_reject_when_environment_full(local_store, db_counts) -> None:
    # 批量任务 Worker 已占满环境唯一槽位
    assert await local_store.acquire_concurrency_slot("environment", 22, 1, 30, "worker-x:99")
    async with debug_concurrency_slots(
        project_id=11,
        environment_id=22,
        environment_limit=1,
        holder="debug:2:bbb",
        ttl_seconds=30,
    ) as acquired:
        assert acquired is False
    # 环境满额时项目槽位不得被借到一半后遗留在 ZSET 里
    assert "debug:2:bbb" not in _slot_members(local_store, "project", 11)
    assert "debug:2:bbb" not in _slot_members(local_store, "environment", 22)


@pytest.mark.asyncio
async def test_debug_slots_reject_when_project_full(local_store, db_counts) -> None:
    db_counts["project_limit"] = 1
    assert await local_store.acquire_concurrency_slot("project", 11, 1, 30, "worker-x:98")
    async with debug_concurrency_slots(
        project_id=11,
        environment_id=22,
        environment_limit=3,
        holder="debug:3:ccc",
        ttl_seconds=30,
    ) as acquired:
        assert acquired is False


@pytest.mark.asyncio
async def test_debug_slots_fail_open_when_valkey_unavailable(
    monkeypatch, local_store, db_counts
) -> None:
    """Valkey 瞬断：预检返回 None → 仅受 DB 余量约束，有余量即放行且不持有槽位。"""
    calls: list[tuple[str, int]] = []

    async def _unavailable(scope, key, limit):
        calls.append((scope, int(key)))
        return None

    monkeypatch.setattr(local_store, "available_concurrency_slots", _unavailable)
    async with debug_concurrency_slots(
        project_id=11,
        environment_id=22,
        environment_limit=3,
        holder="debug:4:ddd",
        ttl_seconds=30,
    ) as acquired:
        assert acquired is True
    assert ("project", 11) in calls and ("environment", 22) in calls
    assert not _slot_members(local_store, "project", 11)
    assert not _slot_members(local_store, "environment", 22)


@pytest.mark.asyncio
async def test_debug_slots_fail_open_still_capped_by_db_running(
    monkeypatch, local_store, db_counts
) -> None:
    """Valkey 不可用但 DB RUNNING 已达上限：仍拒绝，不会按满额放行。"""
    db_counts["running"] = {22: 3}

    async def _unavailable(scope, key, limit):
        return None

    monkeypatch.setattr(local_store, "available_concurrency_slots", _unavailable)
    async with debug_concurrency_slots(
        project_id=11,
        environment_id=22,
        environment_limit=3,
        holder="debug:5:eee",
        ttl_seconds=30,
    ) as acquired:
        assert acquired is False


@pytest.mark.asyncio
async def test_debug_slots_db_headroom_caps_after_valkey_restart(local_store, db_counts) -> None:
    """Valkey 重启后槽位 ZSET 为空（Redis 余量满额），但 DB RUNNING 已满 → 拒绝（AUDIT-024）。"""
    db_counts["running"] = {22: 2}
    async with debug_concurrency_slots(
        project_id=11,
        environment_id=22,
        environment_limit=2,
        holder="debug:6:fff",
        ttl_seconds=30,
    ) as acquired:
        assert acquired is False
    assert not _slot_members(local_store, "environment", 22)


@pytest.mark.asyncio
async def test_debug_slots_wait_for_release_then_acquire(local_store, db_counts) -> None:
    """满额时在 wait_seconds 内短轮询；占用者释放后成功借出。"""
    assert await local_store.acquire_concurrency_slot("environment", 22, 1, 0.3, "worker-x:97")

    async def _release_soon() -> None:
        await asyncio.sleep(0.3)
        await local_store.release_concurrency_slot("environment", 22, "worker-x:97")

    releaser = asyncio.create_task(_release_soon())
    async with debug_concurrency_slots(
        project_id=11,
        environment_id=22,
        environment_limit=1,
        holder="debug:7:ggg",
        ttl_seconds=30,
        wait_seconds=2.0,
    ) as acquired:
        assert acquired is True
    await releaser
    assert not _slot_members(local_store, "environment", 22)


@pytest.mark.asyncio
async def test_debug_slots_no_scope_passes_through(local_store, db_counts) -> None:
    async with debug_concurrency_slots(
        project_id=None,
        environment_id=None,
        environment_limit=0,
        holder="debug:8:hhh",
        ttl_seconds=30,
    ) as acquired:
        assert acquired is True
    assert not local_store._local_slots


def test_build_debug_holder_is_globally_unique() -> None:
    a = build_debug_holder("debug", 1)
    b = build_debug_holder("debug", 1)
    assert a != b
    assert a.startswith("debug:1:")
