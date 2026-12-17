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
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import bindparam, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.core.cache import read_cache
from agent_eval.core.config import settings
from agent_eval.core.control_store import control_store
from agent_eval.core.exceptions import ConflictError, ValidationError
from agent_eval.core.logging import get_logger
from agent_eval.db.base import now
from agent_eval.db.session import open_bypass_session, open_scoped_session
from agent_eval.models.environment import Environment
from agent_eval.models.maintenance import MaintenanceRun
from agent_eval.models.workspace import AgentDomain, Project, ProjectStage
from agent_eval.services.maintenance.retention import RetentionPolicy
from agent_eval.services.storage.trace_store import TraceStorageError, trace_store

logger = get_logger(__name__)

CATEGORY_TRACE = "trace_compaction"
CATEGORY_EXECUTION = "execution_delete"
CATEGORY_TASK = "task_delete"
CATEGORY_ENV_ARCHIVE = "env_archive"
ALL_CATEGORIES = (
    CATEGORY_TRACE,
    CATEGORY_EXECUTION,
    CATEGORY_TASK,
    CATEGORY_ENV_ARCHIVE,
)
_CATEGORY_ALIASES = {
    "trace": CATEGORY_TRACE,
    "turn": CATEGORY_TRACE,
    "execution": CATEGORY_EXECUTION,
    "task": CATEGORY_TASK,
    "batch_task": CATEGORY_TASK,
    "env": CATEGORY_ENV_ARCHIVE,
    "environment": CATEGORY_ENV_ARCHIVE,
    "archive": CATEGORY_ENV_ARCHIVE,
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
      AND e.status NOT IN ('QUEUED', 'RUNNING', 'PENDING')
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
    AND e.status NOT IN ('QUEUED', 'RUNNING', 'PENDING')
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
    SELECT e.id, e.project_id, e.case_id, e.environment_id, e.trace_blob_ref,
           e.project_stage, d.code AS domain_code
    FROM execution_record e
    LEFT JOIN project p ON p.id = e.project_id
    LEFT JOIN agent_domain d ON d.id = p.domain_id
    WHERE {_EXECUTION_VICTIM_WHERE}
    ORDER BY e.id
    LIMIT :batch_size
    FOR UPDATE OF e SKIP LOCKED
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
              OR e.status IN ('QUEUED', 'RUNNING', 'PENDING')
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
_TASK_DELETE_COUNT_SQL = text(
    f"SELECT count(*) FROM batch_task t WHERE {_TASK_DELETE_WHERE}"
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
    #: AUDIT-026：因留存配置非法被跳过的项目及其错误，便于前端标注而非整个接口 500
    errors: list[dict[str, Any]] = field(default_factory=list)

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
    run_ids: list[int] = field(default_factory=list)
    projects: int = 0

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
    async def _target_projects(self, project_id: int | None = None) -> list[Project]:
        """清理目标项目：指定项目时仅该租户；全平台时包含已停用项目。"""
        async with open_bypass_session() as db:
            stmt = select(Project)
            if project_id is not None:
                stmt = stmt.where(Project.id == project_id)
            rows = (
                await db.execute(stmt.order_by(Project.id.asc()))
            ).scalars().all()
            return list(rows)

    async def _domain_code(self, domain_id: int) -> str | None:
        async with open_bypass_session() as db:
            return await db.scalar(
                select(AgentDomain.code).where(AgentDomain.id == domain_id)
            )

    async def _preview_project(
        self,
        project: Project,
        selected: set[str],
        policy: RetentionPolicy,
    ) -> dict[str, int]:
        trace_cutoff = policy.cutoff(policy.trace_retention_days)
        execution_cutoff = policy.cutoff(policy.execution_retention_days)
        task_cutoff = policy.cutoff(policy.task_retention_days)
        reference = now()
        stats = {category: 0 for category in selected}
        async with open_scoped_session(project.id) as db:
            if CATEGORY_TRACE in selected:
                db_rows = int(
                    (
                        await db.execute(
                            _TRACE_COUNT_SQL, {"trace_cutoff": trace_cutoff}
                        )
                    ).scalar_one()
                )
                try:
                    file_rows = await trace_store.count_expired(
                        project_id=project.id,
                        cutoff=trace_cutoff,
                        domain_code=await self._domain_code(project.domain_id),
                        stage=project.stage,
                    )
                except TraceStorageError:
                    file_rows = 0
                stats[CATEGORY_TRACE] = db_rows + file_rows
            if CATEGORY_EXECUTION in selected:
                stats[CATEGORY_EXECUTION] = int(
                    (
                        await db.execute(
                            _EXECUTION_COUNT_SQL,
                            {"execution_cutoff": execution_cutoff},
                        )
                    ).scalar_one()
                )
            if CATEGORY_TASK in selected:
                # R2-D10：预览口径严格匹配当前所选类别——仅 task_delete 时只统计
                # 无任何 execution_record 的任务；同时选 execution_delete 才按
                # 「先清 execution 再清 task」预测待删任务量。
                if CATEGORY_EXECUTION in selected:
                    task_sql = _TASK_COUNT_SQL
                    task_params = {
                        "task_cutoff": task_cutoff,
                        "execution_cutoff": execution_cutoff,
                        "reference": reference,
                    }
                else:
                    task_sql = _TASK_DELETE_COUNT_SQL
                    task_params = {
                        "task_cutoff": task_cutoff,
                        "reference": reference,
                    }
                stats[CATEGORY_TASK] = int(
                    (await db.execute(task_sql, task_params)).scalar_one()
                )
            if CATEGORY_ENV_ARCHIVE in selected:
                stats[CATEGORY_ENV_ARCHIVE] = await self._count_env_archive(
                    db, project
                )
        return stats

    async def preview(
        self,
        categories: list[str] | set[str] | tuple[str, ...] | None = None,
        *,
        project_id: int | None = None,
    ) -> CleanupPreview:
        selected = normalize_categories(categories)
        projects = await self._target_projects(project_id)
        trace_rows = execution_rows = task_rows = 0
        errors: list[dict[str, Any]] = []
        for project in projects:
            # AUDIT-026：单个项目留存配置非法只标注该项目失败，不中断整份预览。
            try:
                policy = self.policy.for_project(project)
                stats = await self._preview_project(project, selected, policy)
            except Exception as exc:
                logger.warning(
                    "清理预览跳过配置非法的项目 project=%s: %s", project.id, exc
                )
                errors.append(
                    {
                        "project_id": int(project.id),
                        "project_code": str(getattr(project, "code", "") or ""),
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )
                continue
            trace_rows += stats.get(CATEGORY_TRACE, 0)
            execution_rows += stats.get(CATEGORY_EXECUTION, 0)
            task_rows += stats.get(CATEGORY_TASK, 0)
        try:
            effective = (
                self.policy
                if project_id is None or not projects
                else self.policy.for_project(projects[0])
            )
        except Exception:
            effective = self.policy
        return CleanupPreview(
            trace_retention_days=effective.trace_retention_days,
            execution_retention_days=effective.execution_retention_days,
            task_retention_days=effective.task_retention_days,
            trace_rows=trace_rows,
            execution_rows=execution_rows,
            task_rows=task_rows,
            errors=errors,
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
        project_id: int | None = None,
        existing_run_id: int | None = None,
    ) -> CleanupResult:
        """执行清理。

        R2 FINAL-27：``existing_run_id`` 用于项目级手动清理——调度器已先落了一条
        ``PENDING`` 请求记录，这里直接**原地接管**同一条 ``MaintenanceRun``
        （PENDING → RUNNING → 终态），不再额外新建一条记录造成「双记录」。
        平台级清理（project_id=None）按项目逐个记录，请求记录作为汇总行保留。
        """
        selected = normalize_categories(categories)
        effective_dry_run = settings.cleanup_dry_run if dry_run is None else bool(dry_run)
        token = uuid.uuid4().hex
        lock_name = (
            f"{CLEANUP_LOCK_NAME}:p_{project_id}"
            if project_id is not None
            else CLEANUP_LOCK_NAME
        )
        if not await control_store.acquire_lock(
            lock_name, token, settings.cleanup_lock_ttl_seconds
        ):
            raise ConflictError("数据清理任务正在执行，请稍后再试")

        started_at = now()
        stats: dict[str, int] = {category: 0 for category in selected}
        run_ids: list[int] = []
        first_error: Exception | None = None
        projects: list[Project] = []
        try:
            projects = await self._target_projects(project_id)
            for project in projects:
                run_id: int | None = None
                project_started = now()
                project_status = "COMPLETED"
                project_error: str | None = None
                project_stats: dict[str, int] = {}
                policy: RetentionPolicy | None = None
                try:
                    run_id = await self._start_run(
                        project_id=project.id,
                        dry_run=effective_dry_run,
                        categories=selected,
                        operator=operator,
                        trigger=trigger,
                        started_at=project_started,
                        existing_run_id=(
                            existing_run_id if project_id is not None and project.id == project_id else None
                        ),
                    )
                    run_ids.append(run_id)
                    # AUDIT-026：留存配置解析移入 per-project 保护块——单个项目配置非法
                    # 只把该项目的 run 标 FAILED 并继续清理其余项目，不再跳出整个循环。
                    policy = self.policy.for_project(project)
                    if effective_dry_run:
                        project_stats = await self._preview_project(
                            project, selected, policy
                        )
                    else:
                        if CATEGORY_TRACE in selected:
                            project_stats[CATEGORY_TRACE] = await self._run_trace(
                                project, policy, token, lock_name
                            )
                        if CATEGORY_EXECUTION in selected:
                            project_stats[CATEGORY_EXECUTION] = await self._run_execution(
                                project, policy, token, lock_name
                            )
                        if CATEGORY_TASK in selected:
                            project_stats[CATEGORY_TASK] = await self._run_task(
                                project, policy, token, lock_name
                            )
                        if CATEGORY_ENV_ARCHIVE in selected:
                            project_stats[CATEGORY_ENV_ARCHIVE] = (
                                await self._run_env_archive(project)
                            )
                except asyncio.CancelledError:
                    project_status = "FAILED"
                    project_error = "数据清理任务被取消"
                    logger.warning("数据清理任务被取消 project=%s", project.id)
                    raise
                except Exception as exc:
                    project_status = "FAILED"
                    project_error = f"{type(exc).__name__}: {exc}"
                    if isinstance(exc, ValidationError):
                        # 项目级配置错误：该项目的 run 已标 FAILED，不阻断其余项目，
                        # 也不再把整次平台清理判为失败（告警即可）。
                        logger.warning(
                            "项目留存配置非法，已跳过清理 project=%s run=%s: %s",
                            project.id,
                            run_id,
                            exc,
                        )
                    elif first_error is None:
                        first_error = exc
                    if not isinstance(exc, ValidationError):
                        logger.exception(
                            "数据清理失败 project=%s run=%s", project.id, run_id
                        )
                finally:
                    for category, value in project_stats.items():
                        stats[category] = stats.get(category, 0) + int(value)
                    if run_id is not None:
                        with contextlib.suppress(BaseException):
                            await asyncio.wait_for(
                                asyncio.shield(
                                    self._finish_run(
                                        project.id,
                                        run_id,
                                        status=project_status,
                                        stats=project_stats,
                                        error_message=project_error,
                                        finished_at=now(),
                                    )
                                ),
                                timeout=5.0,
                            )
            if first_error is not None:
                raise first_error
        finally:
            finished_at = now()
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(
                    asyncio.shield(control_store.release_lock(lock_name, token)),
                    timeout=5.0,
                )
        if not effective_dry_run:
            for project in projects:
                await read_cache.bump_epoch("stats_p", project.id)
            await read_cache.bump_epoch("overview", "global")
        return CleanupResult(
            run_id=run_ids[-1] if run_ids else None,
            dry_run=effective_dry_run,
            categories=sorted(selected),
            stats=stats,
            status="COMPLETED",
            started_at=started_at,
            finished_at=finished_at,
            run_ids=run_ids,
            projects=len(projects),
        )

    # ------------------------------------------------------------------ #
    # 批次
    # ------------------------------------------------------------------ #
    async def _run_trace(
        self,
        project: Project,
        policy: RetentionPolicy,
        lock_token: str,
        lock_name: str = CLEANUP_LOCK_NAME,
    ) -> int:
        trace_cutoff = policy.cutoff(policy.trace_retention_days)
        total = 0
        try:
            total += await trace_store.delete_expired(
                project_id=project.id,
                cutoff=trace_cutoff,
                domain_code=await self._domain_code(project.domain_id),
                stage=project.stage,
            )
        except TraceStorageError:
            logger.warning("Trace 文件清理失败 project=%s", project.id, exc_info=True)
        for _ in range(policy.max_batches_per_cycle):
            await self._renew_lock(lock_name, lock_token)
            async with open_scoped_session(project.id) as db:
                rows = (
                    await db.execute(
                        _TRACE_COMPACT_SQL,
                        {
                            "trace_cutoff": trace_cutoff,
                            "batch_size": policy.batch_size,
                        },
                    )
                ).fetchall()
                await db.commit()
            if not rows:
                break
            total += len(rows)
            await self._pause(policy)
        return total

    async def _run_execution(
        self,
        project: Project,
        policy: RetentionPolicy,
        lock_token: str,
        lock_name: str = CLEANUP_LOCK_NAME,
    ) -> int:
        total = 0
        execution_cutoff = policy.cutoff(policy.execution_retention_days)
        for _ in range(policy.max_batches_per_cycle):
            await self._renew_lock(lock_name, lock_token)
            async with open_scoped_session(project.id) as db:
                deleted = await self._delete_execution_batch(
                    db, execution_cutoff, policy.batch_size
                )
            if deleted == 0:
                break
            total += deleted
            await self._pause(policy)
        return total

    async def _run_task(
        self,
        project: Project,
        policy: RetentionPolicy,
        lock_token: str,
        lock_name: str = CLEANUP_LOCK_NAME,
    ) -> int:
        total = 0
        execution_cutoff = policy.cutoff(policy.execution_retention_days)
        task_cutoff = policy.cutoff(policy.task_retention_days)
        reference = now()
        for _ in range(policy.max_batches_per_cycle):
            await self._renew_lock(lock_name, lock_token)
            async with open_scoped_session(project.id) as db:
                rows = (
                    await db.execute(
                        _TASK_VICTIM_SQL,
                        {
                            "task_cutoff": task_cutoff,
                            "execution_cutoff": execution_cutoff,
                            "reference": reference,
                            "batch_size": policy.batch_size,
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
            await self._pause(policy)
        return total

    async def _delete_execution_batch(
        self,
        db: AsyncSession,
        execution_cutoff: datetime,
        batch_size: int | None = None,
    ) -> int:
        rows = (
            await db.execute(
                _EXECUTION_VICTIM_SQL,
                {
                    "execution_cutoff": execution_cutoff,
                    "batch_size": batch_size or self.policy.batch_size,
                },
            )
        ).fetchall()
        ids = [int(row[0]) for row in rows]
        if not ids:
            await db.rollback()
            return 0
        # D5-03：热删同步清冷对象——行被删除后冷盘 Trace 成为不可达孤儿（直到自身 TTL），
        # 且「重拉调用链」会复活只含遥测的文件；按 trace_blob_ref 先删冷盘再删热行。
        for row in rows:
            project_id = int(row[1]) if row[1] is not None else None
            ref = str(row[4]) if row[4] else None
            if project_id is None or not ref:
                continue
            try:
                await trace_store.delete_execution_trace(
                    project_id=project_id,
                    ref=ref,
                    domain_code=str(row[6]) if row[6] else None,
                    stage=str(row[5]) if row[5] else None,
                )
            except Exception:  # 冷盘清理失败不得阻塞热数据清理
                logger.warning(
                    "清理执行记录时删除冷盘 Trace 失败 execution=%s ref=%s",
                    int(row[0]),
                    ref,
                    exc_info=True,
                )
        affected: dict[tuple[int, int], set[int]] = {}
        for row in rows:
            project_id = int(row[1]) if row[1] is not None else None
            case_id = int(row[2]) if row[2] is not None else None
            if project_id is None or case_id is None:
                continue
            envs = affected.setdefault((project_id, case_id), set())
            if row[3] is not None:
                envs.add(int(row[3]))
        # 显式删子表，避免依赖 CASCADE 时无法分批控制。
        await db.execute(_DELETE_TURNS_SQL, {"ids": ids})
        await db.execute(_DELETE_JUDGES_SQL, {"ids": ids})
        await db.execute(_DELETE_FACTS_SQL, {"ids": ids})
        await db.execute(_DELETE_EXECUTIONS_SQL, {"ids": ids})
        await db.commit()
        from agent_eval.services.case_workbench.exec_stats import (
            refresh_case_execution_stat_batch,
        )

        grouped: dict[int, list[tuple[int, set[int]]]] = {}
        for (project_id, case_id), envs in affected.items():
            grouped.setdefault(project_id, []).append((case_id, envs))
        for project_id, targets in grouped.items():
            ordered = sorted(targets, key=lambda item: item[0])
            for start in range(0, len(ordered), 100):
                chunk = ordered[start : start + 100]
                try:
                    await refresh_case_execution_stat_batch(
                        db,
                        project_id=project_id,
                        targets=[(case_id, sorted(envs)) for case_id, envs in chunk],
                        commit=True,
                    )
                except Exception:
                    # PG 事务在异常后已 aborted；必须先回滚，否则同批次后续
                    # 重算会全部 InFailedSqlTransaction。
                    await db.rollback()
                    logger.warning(
                        "重算执行态读模型失败 project_id=%s cases=%s",
                        project_id,
                        [case_id for case_id, _ in chunk],
                        exc_info=True,
                    )
        return len(ids)

    # ------------------------------------------------------------------ #
    # 开发环境自动归档
    # ------------------------------------------------------------------ #
    def _env_archive_cutoff(self) -> datetime:
        return now() - timedelta(days=max(1, int(settings.dev_env_archive_days)))

    def _env_archive_condition(self) -> list[Any]:
        cutoff = self._env_archive_cutoff()
        return [
            Environment.visibility == "PERSONAL",
            Environment.is_archived.is_(False),
            func.coalesce(
                Environment.last_used_at, Environment.created_at
            ) < cutoff,
        ]

    async def _count_env_archive(
        self, db: AsyncSession, project: Project
    ) -> int:
        if project.stage != ProjectStage.DEV:
            return 0
        return int(
            await db.scalar(
                select(func.count())
                .select_from(Environment)
                .where(*self._env_archive_condition())
            )
            or 0
        )

    async def _run_env_archive(self, project: Project) -> int:
        if project.stage != ProjectStage.DEV:
            return 0
        async with open_scoped_session(project.id) as db:
            result = await db.execute(
                update(Environment)
                .where(*self._env_archive_condition())
                .values(is_archived=True, updated_at=now())
            )
            await db.commit()
            return int(result.rowcount or 0)

    async def _renew_lock(
        self, lock_name: str, token: str
    ) -> None:
        renewed = await control_store.renew_lock(
            lock_name, token, settings.cleanup_lock_ttl_seconds
        )
        if not renewed:
            raise ConflictError("数据清理运行锁已失效，已停止后续批次")

    async def _pause(self, policy: RetentionPolicy | None = None) -> None:
        sleep_ms = (policy or self.policy).sleep_ms
        if sleep_ms > 0:
            await asyncio.sleep(sleep_ms / 1000)

    # ------------------------------------------------------------------ #
    # 审计
    # ------------------------------------------------------------------ #
    async def _start_run(
        self,
        *,
        project_id: int,
        dry_run: bool,
        categories: set[str],
        operator: str | None,
        trigger: str,
        started_at: datetime,
        existing_run_id: int | None = None,
    ) -> int:
        async with open_scoped_session(project_id) as db:
            if existing_run_id is not None:
                # R2 FINAL-27：原地接管调度器预创建的 PENDING 请求记录，避免双记录
                row = await db.get(MaintenanceRun, existing_run_id)
                if (
                    row is not None
                    and int(row.project_id or 0) == int(project_id)
                    and str(row.status) == "PENDING"
                ):
                    row.status = "RUNNING"
                    row.dry_run = dry_run
                    row.categories = sorted(categories)
                    row.operator = operator
                    row.trigger_type = trigger
                    row.started_at = started_at
                    row.error_message = None
                    row.finished_at = None
                    await db.commit()
                    return int(row.id)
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
        project_id: int,
        run_id: int,
        *,
        status: str,
        stats: dict[str, int],
        error_message: str | None,
        finished_at: datetime,
    ) -> None:
        try:
            async with open_scoped_session(project_id) as db:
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

# ---------------------------------------------------------------------- #
# 僵死清理记录自愈（R2 FINAL-27）
# ---------------------------------------------------------------------- #
async def reconcile_stale_maintenance_runs(
    *, stale_minutes: float | None = None, limit: int = 500
) -> int:
    """把超过阈值且无清理锁持有的陈旧 ``PENDING`` / ``RUNNING`` 记录收口为 ``FAILED``。

    进程异常中断（强杀 / OOM）会留下永久 ``PENDING`` / ``RUNNING`` 的记录；
    启动与定时巡检时调用本函数对账：仍在持锁的记录视为真实在跑，跳过不碰。
    """
    threshold_minutes = (
        float(stale_minutes)
        if stale_minutes is not None
        else max(30.0, float(settings.cleanup_lock_ttl_seconds) / 60.0 * 2)
    )
    threshold = now() - timedelta(minutes=threshold_minutes)
    reconciled = 0
    async with open_bypass_session() as db:
        rows = (
            await db.execute(
                select(
                    MaintenanceRun.id,
                    MaintenanceRun.project_id,
                    MaintenanceRun.status,
                    MaintenanceRun.started_at,
                )
                .where(
                    MaintenanceRun.status.in_(["PENDING", "RUNNING"]),
                    MaintenanceRun.started_at < threshold,
                )
                .order_by(MaintenanceRun.id.asc())
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
        ).all()
        platform_locked = await control_store.is_locked(CLEANUP_LOCK_NAME)
        for run_id, project_id, _status, _started_at in rows:
            if platform_locked:
                continue
            if project_id is not None and await control_store.is_locked(
                f"{CLEANUP_LOCK_NAME}:p_{int(project_id)}"
            ):
                continue
            await db.execute(
                update(MaintenanceRun)
                .where(MaintenanceRun.id == run_id)
                .values(
                    status="FAILED",
                    error_message="进程异常中断未收口，已由启动自愈/定时巡检标记为失败",
                    finished_at=now(),
                )
            )
            reconciled += 1
        if reconciled:
            await db.commit()
        else:
            await db.rollback()
    if reconciled:
        logger.warning("收口僵死数据清理记录 count=%d", reconciled)
    return reconciled
