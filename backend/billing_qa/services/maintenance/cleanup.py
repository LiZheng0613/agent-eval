"""调用链/执行记录/历史任务的数据清理。

清理分三步：

1. 调用链瘦身：清空 14 天前的 ``turn_trace`` 重字段，保留
   ``query`` / ``final_answer`` 轻量对话；
2. 执行记录删除：删除 30 天前的 ``execution_record`` 及其
   ``turn_trace`` / ``judge_result`` / ``fact_result``；
3. 历史任务删除：删除 30 天前、已结束且未在调度中的 ``batch_task``。

所有删除按批提交，并跳过运行中/等待中的任务，避免影响在线执行。
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from billing_qa.core.config import settings
from billing_qa.core.control_store import control_store
from billing_qa.core.exceptions import ConflictError, ValidationError
from billing_qa.core.logging import get_logger
from billing_qa.db.base import now
from billing_qa.db.session import SessionLocal
from billing_qa.models.maintenance import MaintenanceRun
from billing_qa.services.maintenance.retention import RetentionPolicy

logger = get_logger(__name__)

CATEGORY_TRACE = "trace_compaction"
CATEGORY_EXECUTION = "execution_delete"
CATEGORY_TASK = "task_delete"
ALL_CATEGORIES = (CATEGORY_TRACE, CATEGORY_EXECUTION, CATEGORY_TASK)
_CATEGORY_ALIASES = {
    "trace": CATEGORY_TRACE,
    "turn": CATEGORY_TRACE,
    "execution": CATEGORY_EXECUTION,
    "task": CATEGORY_TASK,
    "batch_task": CATEGORY_TASK,
}
CLEANUP_LOCK_NAME = f"{settings.redis_key_prefix}lock:maintenance:cleanup"

_TRACE_HEAVY_CONDITION = """
    AND (
        t.request_payload IS NOT NULL
        OR t.response_raw IS NOT NULL
        OR t.raw_db_data IS NOT NULL
        OR t.tool_calls IS NOT NULL
        OR t.evidence IS NOT NULL
        OR t.rendered_prompt IS NOT NULL
        OR t.simulator_thought IS NOT NULL
        OR t.hidden_context_released IS NOT NULL
        OR t.generated_sql IS NOT NULL
        OR t.api_params IS NOT NULL
    )
"""

_TRACE_VICTIM_FROM = f"""
    FROM turn_trace t
    JOIN execution_record e ON e.id = t.execution_id
    WHERE e.finished_at < :trace_cutoff
      AND e.status NOT IN ('RUNNING', 'PENDING')
      {_TRACE_HEAVY_CONDITION}
"""

_TRACE_COUNT_SQL = text(f"SELECT count(*) {_TRACE_VICTIM_FROM}")

_TRACE_COMPACT_SQL = text(
    f"""
    WITH victims AS (
        SELECT t.id
        {_TRACE_VICTIM_FROM}
        ORDER BY t.id
        LIMIT :batch_size
        FOR UPDATE SKIP LOCKED
    )
    UPDATE turn_trace t
    SET request_payload = NULL,
        response_raw = NULL,
        raw_db_data = NULL,
        tool_calls = NULL,
        evidence = NULL,
        rendered_prompt = NULL,
        simulator_thought = NULL,
        hidden_context_released = NULL,
        generated_sql = NULL,
        api_params = NULL
    FROM victims v
    WHERE t.id = v.id
    RETURNING t.id
    """
)

_EXECUTION_VICTIM_WHERE = """
    e.finished_at < :execution_cutoff
    AND e.status NOT IN ('RUNNING', 'PENDING')
    AND (
        e.task_id IS NULL
        OR NOT EXISTS (
            SELECT 1
            FROM batch_task t
            WHERE t.id = e.task_id
              AND (
                  t.status IN ('RUNNING', 'PENDING', 'SCHEDULED')
                  OR t.control_state IN ('RUNNING', 'ABORTING')
              )
        )
    )
"""

_EXECUTION_COUNT_SQL = text(
    f"SELECT count(*) FROM execution_record e WHERE {_EXECUTION_VICTIM_WHERE}"
)

_EXECUTION_VICTIM_SQL = text(
    f"""
    SELECT e.id
    FROM execution_record e
    WHERE {_EXECUTION_VICTIM_WHERE}
    ORDER BY e.id
    LIMIT :batch_size
    FOR UPDATE SKIP LOCKED
    """
)

_TASK_BASE_WHERE = """
    t.status NOT IN ('RUNNING', 'PENDING', 'SCHEDULED')
    AND t.control_state NOT IN ('RUNNING', 'ABORTING')
    AND NOT (t.schedule_type IN ('DAILY', 'WEEKLY') AND t.schedule_active = true)
    AND (t.next_run_at IS NULL OR t.next_run_at <= :reference)
    AND (
        (t.schedule_type = 'IMMEDIATE'
            AND t.finished_at IS NOT NULL
            AND t.finished_at < :task_cutoff)
        OR (t.schedule_type = 'SCHEDULED'
            AND t.finished_at IS NOT NULL
            AND t.finished_at < :task_cutoff)
        OR (t.schedule_type IN ('DAILY', 'WEEKLY')
            AND t.schedule_active = false
            AND t.updated_at < :task_cutoff)
        OR (t.schedule_source_id IS NOT NULL
            AND t.finished_at IS NOT NULL
            AND t.finished_at < :task_cutoff)
    )
    -- 仍有活跃单用例重试排队/执行中的任务不可清理。
    AND NOT EXISTS (
        SELECT 1
        FROM case_retry_request r
        WHERE r.task_id = t.id
          AND r.status IN ('QUEUED', 'RUNNING')
    )
    -- 计划根任务或上游轮次还挂着活跃/在保留期内的子批次或后续轮次时，不删上游行。
    AND NOT EXISTS (
        SELECT 1
        FROM batch_task c
        WHERE (c.schedule_source_id = t.id OR c.round_prev_id = t.id)
          AND (
              c.status IN ('RUNNING', 'PENDING', 'SCHEDULED')
              OR c.finished_at IS NULL
              OR c.finished_at >= :task_cutoff
          )
    )
"""

# 预览统计口径：允许预测「先清 execution 再清 task」后的待清理任务量
_TASK_PREVIEW_WHERE = (
    _TASK_BASE_WHERE
    + """
    AND NOT EXISTS (
        SELECT 1
        FROM execution_record e
        WHERE e.task_id = t.id
          AND (
              e.finished_at IS NULL
              OR e.finished_at >= :execution_cutoff
              OR e.status IN ('RUNNING', 'PENDING')
          )
    )
"""
)

# 实际删除口径：必须等该任务下所有 execution_record 均已分批清理完毕再删任务，
# 杜绝单独运行 task_delete 或 execution_delete 触及批次上限时触发无界 ON DELETE CASCADE。
_TASK_DELETE_WHERE = (
    _TASK_BASE_WHERE
    + """
    AND NOT EXISTS (
        SELECT 1
        FROM execution_record e
        WHERE e.task_id = t.id
    )
"""
)

_TASK_COUNT_SQL = text(
    f"SELECT count(*) FROM batch_task t WHERE {_TASK_PREVIEW_WHERE}"
)

_TASK_VICTIM_SQL = text(
    f"""
    SELECT t.id
    FROM batch_task t
    WHERE {_TASK_DELETE_WHERE}
    ORDER BY (t.schedule_source_id IS NOT NULL) DESC,
             (t.round_prev_id IS NOT NULL) DESC,
             t.id
    LIMIT :batch_size
    FOR UPDATE SKIP LOCKED
    """
)

_DELETE_TURNS_SQL = text(
    "DELETE FROM turn_trace WHERE execution_id IN :ids"
).bindparams(bindparam("ids", expanding=True))
_DELETE_JUDGES_SQL = text(
    "DELETE FROM judge_result WHERE execution_id IN :ids"
).bindparams(bindparam("ids", expanding=True))
_DELETE_FACTS_SQL = text(
    "DELETE FROM fact_result WHERE execution_id IN :ids"
).bindparams(bindparam("ids", expanding=True))
_DELETE_EXECUTIONS_SQL = text(
    "DELETE FROM execution_record WHERE id IN :ids"
).bindparams(bindparam("ids", expanding=True))
_DELETE_TASKS_SQL = text(
    "DELETE FROM batch_task WHERE id IN :ids"
).bindparams(bindparam("ids", expanding=True))


def normalize_categories(categories: list[str] | set[str] | tuple[str, ...] | None) -> set[str]:
    """把 API/CLI 传入的类别归一化为内部常量；空值表示全部类别。"""
    if not categories:
        return set(ALL_CATEGORIES)
    normalized: set[str] = set()
    unknown: set[str] = set()
    for item in categories:
        key = str(item).strip()
        if not key:
            continue
        mapped = _CATEGORY_ALIASES.get(key, key)
        if mapped not in ALL_CATEGORIES:
            unknown.add(key)
        else:
            normalized.add(mapped)
    if unknown:
        raise ValidationError(f"未知的清理类别: {', '.join(sorted(unknown))}")
    return normalized or set(ALL_CATEGORIES)


@dataclass(slots=True)
class CleanupPreview:
    trace_retention_days: int
    execution_retention_days: int
    task_retention_days: int
    trace_rows: int
    execution_rows: int
    task_rows: int
    generated_at: datetime = field(default_factory=now)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class CleanupResult:
    run_id: int | None
    dry_run: bool
    categories: list[str]
    stats: dict[str, int]
    status: str
    started_at: datetime
    finished_at: datetime
    error_message: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class CleanupService:
    """按保留策略清理调用链与执行域数据。"""

    def __init__(self, policy: RetentionPolicy | None = None) -> None:
        self.policy = policy or RetentionPolicy.from_settings()
        self.policy.validate()

    # ------------------------------------------------------------------ #
    # 预览
    # ------------------------------------------------------------------ #
    async def preview(
        self, categories: list[str] | set[str] | tuple[str, ...] | None = None
    ) -> CleanupPreview:
        selected = normalize_categories(categories)
        trace_cutoff = self.policy.cutoff(self.policy.trace_retention_days)
        execution_cutoff = self.policy.cutoff(self.policy.execution_retention_days)
        task_cutoff = self.policy.cutoff(self.policy.task_retention_days)
        reference = now()
        trace_rows = execution_rows = task_rows = 0
        async with SessionLocal() as db:
            if CATEGORY_TRACE in selected:
                trace_rows = int(
                    (
                        await db.execute(
                            _TRACE_COUNT_SQL, {"trace_cutoff": trace_cutoff}
                        )
                    ).scalar_one()
                )
            if CATEGORY_EXECUTION in selected:
                execution_rows = int(
                    (
                        await db.execute(
                            _EXECUTION_COUNT_SQL,
                            {"execution_cutoff": execution_cutoff},
                        )
                    ).scalar_one()
                )
            if CATEGORY_TASK in selected:
                task_rows = int(
                    (
                        await db.execute(
                            _TASK_COUNT_SQL,
                            {
                                "task_cutoff": task_cutoff,
                                "execution_cutoff": execution_cutoff,
                                "reference": reference,
                            },
                        )
                    ).scalar_one()
                )
        return CleanupPreview(
            trace_retention_days=self.policy.trace_retention_days,
            execution_retention_days=self.policy.execution_retention_days,
            task_retention_days=self.policy.task_retention_days,
            trace_rows=trace_rows,
            execution_rows=execution_rows,
            task_rows=task_rows,
        )

    # ------------------------------------------------------------------ #
    # 执行
    # ------------------------------------------------------------------ #
    async def run(
        self,
        *,
        dry_run: bool | None = None,
        categories: list[str] | set[str] | tuple[str, ...] | None = None,
        operator: str | None = None,
        trigger: str = "MANUAL",
    ) -> CleanupResult:
        selected = normalize_categories(categories)
        effective_dry_run = settings.cleanup_dry_run if dry_run is None else bool(dry_run)
        token = uuid.uuid4().hex
        if not await control_store.acquire_lock(
            CLEANUP_LOCK_NAME, token, settings.cleanup_lock_ttl_seconds
        ):
            raise ConflictError("数据清理任务正在执行，请稍后再试")

        started_at = now()
        run_id: int | None = None
        stats: dict[str, int] = {}
        error_message: str | None = None
        status = "SUCCESS"
        try:
            run_id = await self._start_run(
                dry_run=effective_dry_run,
                categories=selected,
                operator=operator,
                trigger=trigger,
                started_at=started_at,
            )
            if effective_dry_run:
                preview = await self.preview(selected)
                if CATEGORY_TRACE in selected:
                    stats[CATEGORY_TRACE] = preview.trace_rows
                if CATEGORY_EXECUTION in selected:
                    stats[CATEGORY_EXECUTION] = preview.execution_rows
                if CATEGORY_TASK in selected:
                    stats[CATEGORY_TASK] = preview.task_rows
            else:
                if CATEGORY_TRACE in selected:
                    stats[CATEGORY_TRACE] = await self._run_trace(token)
                if CATEGORY_EXECUTION in selected:
                    stats[CATEGORY_EXECUTION] = await self._run_execution(token)
                if CATEGORY_TASK in selected:
                    stats[CATEGORY_TASK] = await self._run_task(token)
        except asyncio.CancelledError:
            status = "FAILED"
            error_message = "数据清理任务被取消"
            logger.warning("数据清理任务被取消 run=%s", run_id)
            raise
        except Exception as exc:
            status = "FAILED"
            error_message = f"{type(exc).__name__}: {exc}"
            logger.exception("数据清理失败 run=%s", run_id)
            raise
        finally:
            finished_at = now()
            if run_id is not None:
                with contextlib.suppress(BaseException):
                    await asyncio.wait_for(
                        asyncio.shield(
                            self._finish_run(
                                run_id,
                                status=status,
                                stats=stats,
                                error_message=error_message,
                                finished_at=finished_at,
                            )
                        ),
                        timeout=5.0,
                    )
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(
                    asyncio.shield(control_store.release_lock(CLEANUP_LOCK_NAME, token)),
                    timeout=5.0,
                )
        return CleanupResult(
            run_id=run_id,
            dry_run=effective_dry_run,
            categories=sorted(selected),
            stats=stats,
            status=status,
            started_at=started_at,
            finished_at=finished_at,
            error_message=error_message,
        )

    # ------------------------------------------------------------------ #
    # 批次
    # ------------------------------------------------------------------ #
    async def _run_trace(self, lock_token: str) -> int:
        total = 0
        for _ in range(self.policy.max_batches_per_cycle):
            await self._renew_lock(lock_token)
            async with SessionLocal() as db:
                rows = (
                    await db.execute(
                        _TRACE_COMPACT_SQL,
                        {
                            "trace_cutoff": self.policy.cutoff(
                                self.policy.trace_retention_days
                            ),
                            "batch_size": self.policy.batch_size,
                        },
                    )
                ).fetchall()
                await db.commit()
            if not rows:
                break
            total += len(rows)
            await self._pause()
        return total

    async def _run_execution(self, lock_token: str) -> int:
        total = 0
        execution_cutoff = self.policy.cutoff(self.policy.execution_retention_days)
        for _ in range(self.policy.max_batches_per_cycle):
            await self._renew_lock(lock_token)
            async with SessionLocal() as db:
                deleted = await self._delete_execution_batch(db, execution_cutoff)
            if deleted == 0:
                break
            total += deleted
            await self._pause()
        return total

    async def _run_task(self, lock_token: str) -> int:
        total = 0
        execution_cutoff = self.policy.cutoff(self.policy.execution_retention_days)
        task_cutoff = self.policy.cutoff(self.policy.task_retention_days)
        reference = now()
        for _ in range(self.policy.max_batches_per_cycle):
            await self._renew_lock(lock_token)
            async with SessionLocal() as db:
                rows = (
                    await db.execute(
                        _TASK_VICTIM_SQL,
                        {
                            "task_cutoff": task_cutoff,
                            "execution_cutoff": execution_cutoff,
                            "reference": reference,
                            "batch_size": self.policy.batch_size,
                        },
                    )
                ).fetchall()
                ids = [int(row[0]) for row in rows]
                if not ids:
                    await db.rollback()
                    break
                await db.execute(_DELETE_TASKS_SQL, {"ids": ids})
                await db.commit()
            total += len(ids)
            await self._pause()
        return total

    async def _delete_execution_batch(
        self, db: AsyncSession, execution_cutoff: datetime
    ) -> int:
        rows = (
            await db.execute(
                _EXECUTION_VICTIM_SQL,
                {
                    "execution_cutoff": execution_cutoff,
                    "batch_size": self.policy.batch_size,
                },
            )
        ).fetchall()
        ids = [int(row[0]) for row in rows]
        if not ids:
            await db.rollback()
            return 0
        # 显式删子表，避免依赖 CASCADE 时无法分批控制。
        await db.execute(_DELETE_TURNS_SQL, {"ids": ids})
        await db.execute(_DELETE_JUDGES_SQL, {"ids": ids})
        await db.execute(_DELETE_FACTS_SQL, {"ids": ids})
        await db.execute(_DELETE_EXECUTIONS_SQL, {"ids": ids})
        await db.commit()
        return len(ids)

    async def _renew_lock(self, token: str) -> None:
        renewed = await control_store.renew_lock(
            CLEANUP_LOCK_NAME, token, settings.cleanup_lock_ttl_seconds
        )
        if not renewed:
            raise ConflictError("数据清理运行锁已失效，已停止后续批次")

    async def _pause(self) -> None:
        if self.policy.sleep_ms > 0:
            await asyncio.sleep(self.policy.sleep_ms / 1000)

    # ------------------------------------------------------------------ #
    # 审计
    # ------------------------------------------------------------------ #
    async def _start_run(
        self,
        *,
        dry_run: bool,
        categories: set[str],
        operator: str | None,
        trigger: str,
        started_at: datetime,
    ) -> int:
        async with SessionLocal() as db:
            row = MaintenanceRun(
                job_name="data_cleanup",
                trigger_type=trigger,
                operator=operator,
                dry_run=dry_run,
                status="RUNNING",
                categories=sorted(categories),
                stats={},
                started_at=started_at,
            )
            db.add(row)
            await db.commit()
            return int(row.id)

    async def _finish_run(
        self,
        run_id: int,
        *,
        status: str,
        stats: dict[str, int],
        error_message: str | None,
        finished_at: datetime,
    ) -> None:
        try:
            async with SessionLocal() as db:
                row = await db.get(MaintenanceRun, run_id)
                if row is None:
                    return
                row.status = status
                row.stats = dict(stats)
                row.error_message = error_message
                row.finished_at = finished_at
                await db.commit()
        except Exception:
            logger.exception("写入清理运行结果失败 run=%s", run_id)
