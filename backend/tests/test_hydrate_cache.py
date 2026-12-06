"""P2-04：批量 hydrate 时同一 Trace 文件仅读盘 / 解压一次。"""

from __future__ import annotations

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
