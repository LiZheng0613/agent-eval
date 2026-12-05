"""Trace 冷热分离读取辅助：透明向后兼容旧内联数据。

读取顺序：

1. ``turn_trace.trace_blob_ref`` 指向的 ``.json.zst``；
2. 旧数据回退到 PostgreSQL ``turn_trace`` 内联重字段；

用例快照读取顺序：

1. ``execution_record.case_snapshot``（旧数据/落盘回退）；
2. 执行轨迹文件中的 ``case_snapshot``（新数据，避免 PG 500× 冗余）；
3. ``test_case_revision`` 按 ``(case_id, case_version)`` 回查。

前端 Trace 页面无需感知冷热布局。
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from contextvars import ContextVar
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from billing_qa.core.context import current_domain_code_var, current_project_stage_var
from billing_qa.core.logging import get_logger
from billing_qa.models.execution import ExecutionRecord, TurnTrace
from billing_qa.models.test_case import TestCaseRevision
from billing_qa.services.storage.trace_store import (
    HEAVY_TRACE_FIELDS,
    TraceStorageError,
    trace_store,
)

logger = get_logger(__name__)

#: 请求级 Trace 解压缓存（P2-04）：同一导出批次内相同 (project_id, ref) 只读盘 / 解压一次。
#: 由 hydrate_execution_records 开启；None 表示未开启（单条详情读取不缓存）。
_blob_cache: ContextVar[dict[tuple[int, str], dict[str, Any] | None] | None] = ContextVar(
    "trace_blob_cache", default=None
)


async def _read_blob(project_id: int, ref: str) -> dict[str, Any] | None:
    cache = _blob_cache.get()
    key = (int(project_id), str(ref))
    if cache is not None and key in cache:
        return cache[key]
    data: dict[str, Any] | None
    try:
        data = await trace_store.read_execution_trace(
            project_id=project_id,
            ref=ref,
            domain_code=current_domain_code_var.get(),
            stage=current_project_stage_var.get(),
        )
    except TraceStorageError:
        logger.warning(
            "Trace 文件读取失败，回退内联列 project=%s ref=%s",
            project_id,
            ref,
            exc_info=True,
        )
        data = None
    if cache is not None:
        cache[key] = data
    return data


def _apply_turn_payloads(
    turns: Iterable[TurnTrace], data: dict[str, Any] | None
) -> int:
    if not data:
        return 0
    turn_map = data.get("turns") or {}
    hydrated = 0
    for turn in turns:
        payload = turn_map.get(str(turn.turn_index))
        if not isinstance(payload, dict):
            continue
        for field in HEAVY_TRACE_FIELDS:
            if field in payload:
                setattr(turn, field, payload.get(field))
        if "final_answer" in payload:
            turn.final_answer = payload.get("final_answer")
        hydrated += 1
    return hydrated


async def hydrate_turns(turns: Iterable[TurnTrace] | None) -> int:
    """把轨迹文件中的重型字段回填到 TurnTrace ORM 对象，返回成功回填的轮次数。

    同一执行的多轮共用一个 ``.json.zst``，按 ``(project_id, ref)`` 分组只读一次。
    """
    if not turns:
        return 0
    grouped: dict[tuple[int, str], list[TurnTrace]] = {}
    for turn in turns:
        ref = getattr(turn, "trace_blob_ref", None)
        project_id = getattr(turn, "project_id", None)
        if not ref:
            continue
        if project_id is None:
            logger.debug(
                "Trace 缺少 project_id，跳过 hydration execution=%s turn=%s",
                getattr(turn, "execution_id", None),
                getattr(turn, "turn_index", None),
            )
            continue
        grouped.setdefault((int(project_id), str(ref)), []).append(turn)

    hydrated = 0
    for (project_id, ref), items in grouped.items():
        data = await _read_blob(project_id, ref)
        hydrated += _apply_turn_payloads(items, data)
    return hydrated


async def _load_revision_snapshot(
    db: AsyncSession, record: ExecutionRecord
) -> dict[str, Any]:
    case_id = getattr(record, "case_id", None)
    case_version = getattr(record, "case_version", None)
    if case_id is not None and case_version is not None:
        snapshot = await db.scalar(
            select(TestCaseRevision.snapshot).where(
                TestCaseRevision.case_id == int(case_id),
                TestCaseRevision.version == int(case_version),
            )
        )
        if isinstance(snapshot, dict) and snapshot:
            record.case_snapshot = snapshot
            return snapshot
    return {}


async def load_case_snapshot(
    db: AsyncSession,
    record: ExecutionRecord,
) -> dict[str, Any]:
    """加载执行时冻结的用例快照，兼容旧内联 / 新轨迹文件 / 版本表三种来源。"""
    current = getattr(record, "case_snapshot", None)
    if current:
        return current

    ref = getattr(record, "trace_blob_ref", None)
    project_id = getattr(record, "project_id", None)
    if ref and project_id is not None:
        data = await _read_blob(int(project_id), str(ref))
        snapshot = (data or {}).get("case_snapshot")
        if isinstance(snapshot, dict) and snapshot:
            record.case_snapshot = snapshot
            return snapshot
    return await _load_revision_snapshot(db, record)


async def hydrate_execution_detail(
    db: AsyncSession,
    record: ExecutionRecord,
    turns: Iterable[TurnTrace] | None = None,
) -> ExecutionRecord:
    """统一读辅助：还原轮次重型字段与用例快照（原地修改 ORM 对象）。"""
    turn_list = list(turns if turns is not None else record.turns)
    record_ref = getattr(record, "trace_blob_ref", None)
    record_project_id = getattr(record, "project_id", None)
    record.trace_expired = False

    # 记录级引用与轮次引用通常相同：只解压一次，同时还原轮次与快照。
    if record_ref and record_project_id is not None:
        data = await _read_blob(int(record_project_id), str(record_ref))
        if data:
            same_ref_turns = [
                turn
                for turn in turn_list
                if getattr(turn, "trace_blob_ref", None) == record_ref
            ]
            _apply_turn_payloads(same_ref_turns, data)
            snapshot = data.get("case_snapshot")
            if isinstance(snapshot, dict) and snapshot:
                record.case_snapshot = snapshot
            telemetry = data.get("telemetry")
            if isinstance(telemetry, dict):
                record.telemetry = telemetry
        else:
            # ref 仍存在但文件已被 TTL 清理：优雅降级为 PG 热数据 + 版本快照。
            record.trace_expired = True

    other_turns = [
        turn
        for turn in turn_list
        if getattr(turn, "trace_blob_ref", None)
        and getattr(turn, "trace_blob_ref", None) != record_ref
    ]
    if other_turns:
        await hydrate_turns(other_turns)

    if not getattr(record, "case_snapshot", None):
        await _load_revision_snapshot(db, record)
    return record


def _collect_record_refs(record: ExecutionRecord) -> list[tuple[int, str]]:
    """收集一条执行记录需要读取的 (project_id, ref)：记录级 + 各轮次级，保持顺序去重。"""
    refs: list[tuple[int, str]] = []
    project_id = getattr(record, "project_id", None)
    record_ref = getattr(record, "trace_blob_ref", None)
    if record_ref and project_id is not None:
        refs.append((int(project_id), str(record_ref)))
    for turn in getattr(record, "turns", None) or []:
        turn_ref = getattr(turn, "trace_blob_ref", None)
        turn_project_id = getattr(turn, "project_id", None)
        if turn_ref and turn_project_id is not None:
            refs.append((int(turn_project_id), str(turn_ref)))
    return refs


#: 批量导出时并发读取 / 解压不同轨迹文件的上限（R2 FINAL-26）
HYDRATE_CONCURRENCY = 8


async def hydrate_execution_records(
    db: AsyncSession,
    records: Iterable[ExecutionRecord],
) -> None:
    """批量 hydrate（导出/列表场景）：开启请求级缓存，同一 Trace 文件仅解压一次。

    R2 FINAL-26：不同轨迹文件以 ``asyncio.Semaphore(8)`` 有限并发读取解压，
    **并发阶段只做纯磁盘 / zstd IO**（``_read_blob``），ORM 对象回填仍在之后串行执行，
    避免 ``AsyncSession`` 跨协程共享写。
    """
    token = _blob_cache.set({})
    try:
        record_list = list(records)
        unique_refs: dict[tuple[int, str], None] = {}
        for record in record_list:
            for key in _collect_record_refs(record):
                unique_refs.setdefault(key)

        semaphore = asyncio.Semaphore(HYDRATE_CONCURRENCY)

        async def _prefetch(key: tuple[int, str]) -> None:
            async with semaphore:
                await _read_blob(*key)

        if unique_refs:
            await asyncio.gather(*(_prefetch(key) for key in unique_refs))
        for record in record_list:
            # 命中请求级缓存：此处不再触发磁盘 IO，仅串行回填 ORM 对象
            await hydrate_execution_detail(db, record, record.turns)
    finally:
        _blob_cache.reset(token)
