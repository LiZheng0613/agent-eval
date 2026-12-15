"""P2-04：批量 hydrate 时同一 Trace 文件仅读盘 / 解压一次。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from agent_eval.services.storage import hydrate as hydrate_module
from agent_eval.services.storage.hydrate import hydrate_execution_records

pytestmark = pytest.mark.asyncio

_PAYLOAD = {
    "case_snapshot": {"query": "q", "case_id": 1},
    "turns": {
        "0": {"request_payload": {"a": 1}, "response_raw": {"b": 2}, "final_answer": "答"},
        "1": {"request_payload": {"a": 2}, "response_raw": {"b": 3}, "final_answer": "答2"},
    },
}


class _Db:
    async def scalar(self, *_args: Any, **_kwargs: Any) -> None:
        return None


def _record(project_id: int, ref: str, execution_id: int) -> Any:
    turns = [
        SimpleNamespace(
            trace_blob_ref=ref,
            project_id=project_id,
            execution_id=execution_id,
            turn_index=index,
            request_payload=None,
            response_raw=None,
            final_answer=None,
        )
        for index in (0, 1)
    ]
    for turn in turns:
        for field in ("request_payload", "response_raw", "final_answer"):
            setattr(turn, field, None)
    return SimpleNamespace(
        id=execution_id,
        trace_blob_ref=ref,
        project_id=project_id,
        case_snapshot=None,
        turns=turns,
        case_id=1,
        case_version=1,
    )


@pytest.fixture
def count_reads(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, str]]:
    calls: list[tuple[int, str]] = []

    async def fake_read(*, project_id: int, ref: str, **_kwargs: Any) -> dict[str, Any]:
        calls.append((project_id, ref))
        return _PAYLOAD

    monkeypatch.setattr(hydrate_module.trace_store, "read_execution_trace", fake_read)
    return calls


async def test_same_ref_is_read_once_across_records(count_reads: list[tuple[int, str]]) -> None:
    records = [_record(7, "p7/e1.json.zst", index) for index in range(1, 6)]
    await hydrate_execution_records(_Db(), records)  # type: ignore[arg-type]
    assert count_reads == [(7, "p7/e1.json.zst")]
    for record in records:
        assert record.case_snapshot == {"query": "q", "case_id": 1}
        assert [turn.request_payload for turn in record.turns] == [{"a": 1}, {"a": 2}]
        assert [turn.final_answer for turn in record.turns] == ["答", "答2"]


async def test_different_refs_are_each_read_once(count_reads: list[tuple[int, str]]) -> None:
    records = [
        _record(7, "p7/a.json.zst", 1),
        _record(7, "p7/b.json.zst", 2),
        _record(8, "p8/a.json.zst", 3),
        _record(7, "p7/a.json.zst", 4),
    ]
    await hydrate_execution_records(_Db(), records)  # type: ignore[arg-type]
    assert sorted(count_reads) == [(7, "p7/a.json.zst"), (7, "p7/b.json.zst"), (8, "p8/a.json.zst")]


async def test_missing_trace_is_cached_and_degrades(
    monkeypatch: pytest.MonkeyPatch, count_reads: list[tuple[int, str]]
) -> None:
    from agent_eval.services.storage.trace_store import TraceStorageError

    async def failing_read(**_kwargs: Any) -> dict[str, Any]:
        count_reads.append((0, "missing"))
        raise TraceStorageError("gone")

    monkeypatch.setattr(hydrate_module.trace_store, "read_execution_trace", failing_read)
    records = [_record(7, "p7/gone.json.zst", index) for index in range(3)]
    await hydrate_execution_records(_Db(), records)  # type: ignore[arg-type]
    assert len(count_reads) == 1
    assert all(record.trace_expired is True for record in records)


async def test_single_detail_read_is_not_cached_across_requests(
    count_reads: list[tuple[int, str]],
) -> None:
    from agent_eval.services.storage.hydrate import hydrate_execution_detail

    record = _record(7, "p7/x.json.zst", 1)
    await hydrate_execution_detail(_Db(), record, record.turns)  # type: ignore[arg-type]
    await hydrate_execution_detail(_Db(), record, record.turns)  # type: ignore[arg-type]
    assert len(count_reads) == 2


# ---- 批量导出按冷盘解压体积切 hydrate 子批（防 OOM） ----------------------------

_SIZES = {"a": 30, "b": 30, "c": 30, "d": 30, "shared": 90}


@pytest.fixture
def stub_sizes(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_estimate(*, project_id: int, ref: str, **_kwargs: Any) -> int:
        return _SIZES[ref] * 1024 * 1024

    monkeypatch.setattr(hydrate_module.trace_store, "estimate_decompressed_size", fake_estimate)


async def test_plan_hydrate_chunks_splits_by_decompressed_budget(stub_sizes) -> None:
    from agent_eval.services.storage.hydrate import plan_hydrate_chunks

    records = [_record(7, ref, index) for index, ref in enumerate(("a", "b", "c", "d"), 1)]
    # 预算 100MB：a+b=60MB 可容纳，c 会到 90MB 仍可容纳，d 会超 → 3 + 1。
    assert await plan_hydrate_chunks(records, budget_bytes=100 * 1024 * 1024) == [3, 1]
    # 预算 60MB：a + b 恰好等于预算（> 才切），c + d 同理。
    assert await plan_hydrate_chunks(records, budget_bytes=60 * 1024 * 1024) == [2, 2]
    # 单条即超预算时仍至少 1 条，不会丢数据。
    assert await plan_hydrate_chunks(records, budget_bytes=1) == [1, 1, 1, 1]
    assert await plan_hydrate_chunks([], budget_bytes=1) == []


async def test_plan_hydrate_chunks_keeps_shared_ref_together(stub_sizes) -> None:
    """共享同一 Trace 文件的记录不被拆开，保持「同一文件只解压一次」。"""
    from agent_eval.services.storage.hydrate import plan_hydrate_chunks

    records = [
        _record(7, "a", 1),
        _record(7, "shared", 2),
        _record(7, "shared", 3),
        _record(7, "b", 4),
    ]
    # a=30 + shared=90 已超 100MB → a 单独一批；shared×2 + b(30)=120MB 再切 → b 单独一批。
    assert await plan_hydrate_chunks(records, budget_bytes=100 * 1024 * 1024) == [1, 2, 1]


async def test_plan_hydrate_chunks_ignores_missing_trace(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_eval.services.storage.hydrate import plan_hydrate_chunks

    async def missing(*, project_id: int, ref: str, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(hydrate_module.trace_store, "estimate_decompressed_size", missing)
    records = [_record(7, "gone", index) for index in range(3)]
    # 冷盘文件缺失（估算 None）视为 0 字节：全部落在同一子批，由 hydrate 优雅降级。
    assert await plan_hydrate_chunks(records, budget_bytes=1) == [3]


async def test_release_hydrated_records_clears_payloads_and_detaches(
    count_reads: list[tuple[int, str]],
) -> None:
    """子批消费后清空 ORM 上的重型回填字段，并把对象从会话剥离（后续修改不会写回 PG）。"""
    from agent_eval.services.storage.hydrate import release_hydrated_records

    class _Session:
        def __init__(self) -> None:
            self.expunged: list[int] = []

        def __contains__(self, record: Any) -> bool:
            return True

        def expunge(self, record: Any) -> None:
            self.expunged.append(record.id)

    record = _record(7, "p7/a.json.zst", 1)
    record.telemetry = {"last_error": "x"}
    await hydrate_execution_records(_Db(), [record])  # type: ignore[arg-type]
    assert record.turns[0].request_payload == {"a": 1}

    session = _Session()
    release_hydrated_records(session, [record])  # type: ignore[arg-type]
    assert session.expunged == [1]
    assert all(turn.request_payload is None for turn in record.turns)
    assert all(turn.response_raw is None for turn in record.turns)
    assert record.telemetry is None
    # 不在会话中的对象（db=None）只清字段，不触碰会话。
    release_hydrated_records(None, [record])
    assert record.turns[0].request_payload is None


async def test_hydrate_slot_limits_concurrent_exports(monkeypatch: pytest.MonkeyPatch) -> None:
    """多用户并发下载：同时处于 hydrate 阶段的导出流不超过 export_hydrate_concurrency。"""
    from agent_eval.core.config import settings
    from agent_eval.services.storage.hydrate import hydrate_slot

    active = 0
    peak = 0

    async def worker() -> None:
        nonlocal active, peak
        async with hydrate_slot():
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.01)
            active -= 1

    async def run_all() -> int:
        nonlocal peak
        peak = 0
        await asyncio.gather(*(worker() for _ in range(4)))
        return peak

    monkeypatch.setattr(settings, "export_hydrate_concurrency", 1)
    hydrate_module._hydrate_semaphores.clear()  # 按新配置重新懒绑定
    assert await run_all() == 1
    monkeypatch.setattr(settings, "export_hydrate_concurrency", 2)
    hydrate_module._hydrate_semaphores.clear()
    assert await run_all() == 2


def test_estimate_decompressed_size_reads_frame_headers_only(tmp_path) -> None:
    """体积估算只读 zstd 帧头：主文件 + journal 各帧解压大小精确求和，不解压。"""
    import json

    import zstandard as zstd

    from agent_eval.services.storage.trace_store import TraceFileStore

    compressor = zstd.ZstdCompressor(level=3)
    main_raw = json.dumps({"turns": {"0": {"response_raw": "甲" * 5000}}}).encode("utf-8")
    path = tmp_path / "exec_1.json.zst"
    path.write_bytes(compressor.compress(main_raw))

    assert TraceFileStore._estimate_sync(path) == len(main_raw)
    assert TraceFileStore._estimate_sync(tmp_path / "missing.json.zst") is None

    journal = TraceFileStore._journal_path(path)
    frame_sizes = []
    with journal.open("wb") as fh:
        for text in ("乙" * 3000, "丙" * 2000):
            raw = json.dumps({"turns": {"1": {"response_raw": text}}}).encode("utf-8")
            frame = compressor.compress(raw)
            frame_sizes.append(len(raw))
            fh.write(len(frame).to_bytes(TraceFileStore._JOURNAL_HEADER, "big"))
            fh.write(frame)

    assert TraceFileStore._estimate_sync(path) == len(main_raw) + sum(frame_sizes)
