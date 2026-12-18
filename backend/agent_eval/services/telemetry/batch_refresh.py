"""批量任务级外部调用链重拉：把整个批次的已结束执行重新排入阶段 B 回填队列。

场景：批量执行期间因网络抖动 / 底座阻塞，定制底座延迟一两个小时才上报调用链，
阶段 A 同步降级 + 阶段 B 有限退避（默认 5/15/45/120s）无法覆盖。任务详情页提供
「重拉调用链」按钮，与单笔重拉（``executions.refresh_execution_telemetry``）同语义，
但按任务一次性处理：

* 不论此前 ``telemetry_status`` 是 NONE / ENRICHED / FAILED / PARTIAL，一律重置为
  ``PENDING`` 且 ``telemetry_attempts=0``，重新走完整退避序列；
* 在途执行（QUEUED / RUNNING）跳过，避免与 Worker 竞态写同一份 Trace；
* 阶段 B 回填按 ``track_key`` 整轨原子替换（P2-9），新拉到的轨道直接覆盖旧数据；
* 仅同步轨道的底座（AUDIT-019）必须先在冷盘写入 ``pending_sync_fallback`` 标记，
  阶段 B 才会真正再次请求底座。该步骤是逐文件解压 / 合并 / 压缩的 I/O，记录数多时
  耗时可达数十秒，因此交由后台协程分批执行，HTTP 请求立即返回。
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.core.logging import get_logger
from agent_eval.db.base import now
from agent_eval.db.session import open_scoped_session
from agent_eval.models.execution import ExecutionRecord
from agent_eval.services.telemetry.scheduler import mark_pending_sync_fallback

logger = get_logger(__name__)

#: 在途执行：Worker 仍在写同一份 Trace，禁止重拉。
INFLIGHT_EXECUTION_STATUSES = ("QUEUED", "RUNNING")
#: 单条 UPDATE / 单批冷盘标记处理的执行数。
CHUNK_SIZE = 200
#: 冷盘标记写入的协程级并发（trace_store 内部另有写信号量兜底）。
FLAG_WRITE_CONCURRENCY = 4

#: 后台协程的强引用集合，避免被 GC 提前回收。
_background_tasks: set[asyncio.Task[Any]] = set()


@dataclass(frozen=True)
class BatchTelemetryTarget:
    """一条可重拉执行的轻量定位信息（只取 id 与冷盘引用，不加载大列）。"""

    execution_id: int
    trace_blob_ref: str | None
    telemetry_status: str | None = None


def _chunked(items: Sequence[Any], size: int) -> Iterator[Sequence[Any]]:
    for start in range(0, len(items), max(1, size)):
        yield items[start : start + size]


async def select_task_telemetry_targets(
    db: AsyncSession, *, task_id: int, environment_id: int
) -> tuple[list[BatchTelemetryTarget], int]:
    """圈出批次内可重拉的执行，返回 (目标列表, 在途跳过数)。

    只按任务绑定的环境过滤：环境未绑定底座时由调用方提前拦截；历史执行若关联
    其他环境（理论不会出现）不纳入，避免被阶段 B 误判为「环境未绑定底座」而收敛 FAILED。
    """
    rows = (
        await db.execute(
            select(
                ExecutionRecord.id,
                ExecutionRecord.trace_blob_ref,
                ExecutionRecord.status,
                ExecutionRecord.telemetry_status,
            )
            .where(
                ExecutionRecord.task_id == task_id,
                ExecutionRecord.environment_id == environment_id,
            )
            .order_by(ExecutionRecord.id)
        )
    ).all()
    targets: list[BatchTelemetryTarget] = []
    skipped = 0
    for row in rows:
        if str(row.status) in INFLIGHT_EXECUTION_STATUSES:
            skipped += 1
            continue
        targets.append(
            BatchTelemetryTarget(
                execution_id=int(row.id),
                trace_blob_ref=(str(row.trace_blob_ref) if row.trace_blob_ref else None),
                telemetry_status=(
                    str(row.telemetry_status)
                    if row.telemetry_status is not None
                    else None
                ),
            )
        )
    return targets, skipped


async def _mark_sync_fallback_flags(
    targets: Sequence[BatchTelemetryTarget],
    *,
    task_id: int,
    project_id: int,
    stage: str | None,
    domain_code: str | None,
) -> None:
    """为仅同步轨道的底座写入 ``pending_sync_fallback`` 冷盘标记（有界并发）。"""

    semaphore = asyncio.Semaphore(FLAG_WRITE_CONCURRENCY)

    async def _one(target: BatchTelemetryTarget) -> None:
        if not target.trace_blob_ref:
            # 没有冷盘引用就无法打标记；阶段 B 会按「无需补拉」直接收敛 ENRICHED。
            return
        async with semaphore:
            try:
                await mark_pending_sync_fallback(
                    project_id=project_id,
                    execution_id=target.execution_id,
                    task_id=task_id,
                    trace_ref=target.trace_blob_ref,
                    domain_code=domain_code,
                    stage=stage,
                )
            except Exception:
                # 单条标记失败不中断整批：该记录仍会入队，最坏情况是被收敛为 ENRICHED。
                logger.warning(
                    "批量重拉写入 pending_sync_fallback 标记失败 execution=%s task=%s",
                    target.execution_id,
                    task_id,
                    exc_info=True,
                )

    await asyncio.gather(*(_one(target) for target in targets))


async def _reset_chunk(db: AsyncSession, execution_ids: Sequence[int]) -> int:
    """把一批执行重置为 PENDING / attempts=0 / 立即到期，返回实际更新行数。

    UPDATE 内再次排除在途状态：圈选与更新之间若恰有用例重试把某行翻回 QUEUED，
    不能覆盖 Worker 正在写入的记录。
    """
    result = await db.execute(
        update(ExecutionRecord)
        .where(
            ExecutionRecord.id.in_(execution_ids),
            ExecutionRecord.status.not_in(INFLIGHT_EXECUTION_STATUSES),
        )
        .values(
            telemetry_status="PENDING",
            telemetry_attempts=0,
            telemetry_next_retry_at=now(),
        )
        .execution_options(synchronize_session=False)
    )
    await db.commit()
    return int(result.rowcount or 0)


async def _filter_refreshable(
    targets: Sequence[BatchTelemetryTarget],
    *,
    project_id: int,
    stage: str | None,
    domain_code: str | None,
) -> list[BatchTelemetryTarget]:
    """D5-02 / D5-03：逐条执行重拉前置守卫，剔除会被阶段 B 写坏 / 复活孤儿的记录。"""
    from agent_eval.services.telemetry.refresh_guard import telemetry_refresh_block_reason

    semaphore = asyncio.Semaphore(FLAG_WRITE_CONCURRENCY)

    async def _one(target: BatchTelemetryTarget) -> BatchTelemetryTarget | None:
        async with semaphore:
            try:
                reason = await telemetry_refresh_block_reason(
                    project_id=project_id,
                    trace_ref=target.trace_blob_ref,
                    domain_code=domain_code,
                    stage=stage,
                    telemetry_status=target.telemetry_status,
                )
            except Exception:
                # 守卫自身失败不阻断整批：按可重拉处理，交由阶段 B 自身的写盘保护兜底。
                logger.warning(
                    "批量重拉前置守卫执行失败 execution=%s", target.execution_id, exc_info=True
                )
                return target
            if reason is None:
                return target
            logger.info(
                "批量重拉跳过 execution=%s reason=%s", target.execution_id, reason
            )
            return None

    kept = await asyncio.gather(*(_one(target) for target in targets))
    return [item for item in kept if item is not None]


async def enqueue_task_telemetry_refresh(
    targets: Sequence[BatchTelemetryTarget],
    *,
    task_id: int,
    sync_only: bool,
    project_id: int,
    stage: str | None,
    domain_code: str | None,
) -> int:
    """把目标执行分批重新排入阶段 B 队列，返回实际入队条数。

    ``sync_only=True`` 时每批先写冷盘标记再翻转状态，保证阶段 B 拾取记录时标记
    一定已就位；否则只需一条 UPDATE，可在请求内同步完成。
    """
    queued = 0
    for chunk in _chunked(targets, CHUNK_SIZE):
        chunk_targets = await _filter_refreshable(
            list(chunk), project_id=project_id, stage=stage, domain_code=domain_code
        )
        if not chunk_targets:
            continue
        async with open_scoped_session(project_id, stage=stage, domain_code=domain_code) as db:
            if sync_only:
                await _mark_sync_fallback_flags(
                    chunk_targets,
                    task_id=task_id,
                    project_id=project_id,
                    stage=stage,
                    domain_code=domain_code,
                )
            queued += await _reset_chunk(db, [item.execution_id for item in chunk_targets])
    logger.info(
        "批量重拉外部调用链已入队 task=%s queued=%d skipped=%d sync_only=%s",
        task_id,
        queued,
        len(targets) - queued,
        sync_only,
    )
    return queued


def spawn_task_telemetry_refresh(
    targets: Sequence[BatchTelemetryTarget],
    *,
    task_id: int,
    project_id: int,
    stage: str | None,
    domain_code: str | None,
) -> None:
    """后台协程执行仅同步轨道底座的批量重拉（冷盘标记为逐文件 I/O，不阻塞请求）。"""

    async def _run() -> None:
        try:
            await enqueue_task_telemetry_refresh(
                targets,
                task_id=task_id,
                sync_only=True,
                project_id=project_id,
                stage=stage,
                domain_code=domain_code,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(
                "批量重拉外部调用链后台入队失败 task=%s targets=%d",
                task_id,
                len(targets),
            )

    task = asyncio.create_task(_run())
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


__all__ = [
    "INFLIGHT_EXECUTION_STATUSES",
    "BatchTelemetryTarget",
    "enqueue_task_telemetry_refresh",
    "select_task_telemetry_targets",
    "spawn_task_telemetry_refresh",
]
