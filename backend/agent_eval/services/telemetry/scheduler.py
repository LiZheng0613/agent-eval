"""阶段 B：外部调用链异步退避回填调度（cron 驱动，FOR UPDATE 围栏防覆盖）。"""

from __future__ import annotations

import asyncio
import random
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.orm import noload, selectinload

from agent_eval.core.config import settings
from agent_eval.core.context import current_secret_values_var
from agent_eval.core.crypto import DecryptionError
from agent_eval.core.logging import get_logger
from agent_eval.db.base import now
from agent_eval.db.session import open_bypass_session, open_scoped_session
from agent_eval.models.environment import Environment
from agent_eval.models.execution import ExecutionRecord, TurnTrace
from agent_eval.models.telemetry_provider import TelemetryProvider
from agent_eval.models.workspace import AgentDomain, Project
from agent_eval.services.storage.hydrate import hydrate_execution_detail, load_case_snapshot
from agent_eval.services.storage.trace_store import (
    RuntimeSecretsReadError,
    TraceStorageError,
    trace_store,
)
from agent_eval.services.telemetry import runner as telemetry_runner
from agent_eval.services.telemetry.client import TelemetryConfigError
from agent_eval.services.telemetry.secret_scope import (
    collect_binding_secret_values,
    collect_environment_secret_values,
    collect_provider_secret_values,
)
from agent_eval.services.telemetry.slot import build_holder, provider_slot

logger = get_logger(__name__)

_PENDING_STATUSES = ("PENDING", "PARTIAL")


#: AUDIT-020：单轮候选中每个底座保底的最大配额占比（``limit // _FAIR_SHARE_DIVISOR``）。
#: 拥塞底座反复 5–15s 顺延的记录最多先占这份配额，剩余槽位再按到期时间全局补齐。
_FAIR_SHARE_DIVISOR = 5


def _defer_delay_seconds(finished_at: datetime | None) -> float:
    """AUDIT-020：槽位拥塞顺延的退避间隔。

    同一条记录被反复顺延时没有任何持久化计数可用，这里以「距执行结束的时长」
    作为代理指标分段拉长间隔（0–2min：5–15s；2–10min：15–30s；之后 30–60s），
    让长期抢不到槽位的记录逐步让出队首，而不是以固定 5–15s 持续抢占候选窗口。
    """
    age = (now() - finished_at).total_seconds() if finished_at is not None else 0.0
    if age < 120:
        base, span = 5.0, 10.0
    elif age < 600:
        base, span = 15.0, 15.0
    else:
        base, span = 30.0, 30.0
    return random.uniform(base, base + span)


async def _candidates(limit: int) -> list[dict[str, Any]]:
    """扫描到期的 PENDING/PARTIAL 记录（按底座公平分桶）。

    AUDIT-020：此前按 ``telemetry_next_retry_at ASC`` 直接取前 N 条——被顺延记录的
    ``next_retry_at`` 永远落在 5–15s 后，拥塞底座只要积累 ≥N 条顺延记录就会
    长期霸占整个候选窗口，其他底座的到期记录永远进不了批次。现改为先按
    ``provider_id`` 分区取_row_number_，每个底座保底 ``limit // 5`` 个名额优先
    入选，剩余槽位再按到期时间全局补齐：任一底座最多「优先」占有限配额，
    其他底座的到期任务始终能被及时拾取。
    """
    batch = max(1, int(limit))
    per_provider_cap = max(1, batch // _FAIR_SHARE_DIVISOR)
    ranked = (
        select(
            ExecutionRecord.id,
            ExecutionRecord.project_id,
            func.coalesce(ExecutionRecord.project_stage, Project.stage).label("stage"),
            ExecutionRecord.reclaim_count,
            ExecutionRecord.telemetry_status,
            ExecutionRecord.telemetry_attempts,
            ExecutionRecord.telemetry_next_retry_at,
            Project.domain_id,
            AgentDomain.code,
            Environment.telemetry_provider_id,
            func.row_number()
            .over(
                partition_by=func.coalesce(Environment.telemetry_provider_id, 0),
                order_by=(
                    ExecutionRecord.telemetry_next_retry_at.asc(),
                    ExecutionRecord.id.asc(),
                ),
            )
            .label("provider_rank"),
        )
        .join(Project, Project.id == ExecutionRecord.project_id)
        .join(AgentDomain, AgentDomain.id == Project.domain_id)
        .outerjoin(Environment, Environment.id == ExecutionRecord.environment_id)
        .where(
            ExecutionRecord.telemetry_status.in_(_PENDING_STATUSES),
            ExecutionRecord.telemetry_next_retry_at.is_not(None),
            ExecutionRecord.telemetry_next_retry_at <= now(),
        )
        .subquery()
    )
    async with open_bypass_session() as db:
        rows = (
            await db.execute(
                select(ranked)
                .order_by(
                    # 每个底座的保底配额优先入选，其余按到期时间全局补齐
                    case((ranked.c.provider_rank <= per_provider_cap, 0), else_=1),
                    ranked.c.telemetry_next_retry_at.asc(),
                    ranked.c.id.asc(),
                )
                .limit(batch)
            )
        ).all()
    return [
        {
            "execution_id": int(row.id),
            "project_id": int(row.project_id),
            "stage": row.stage,
            "reclaim_count": int(row.reclaim_count or 0),
            "status": str(row.telemetry_status),
            "attempts": int(row.telemetry_attempts or 0),
            "domain_id": row.domain_id,
            "domain_code": row.code,
            "provider_id": (
                int(row.telemetry_provider_id)
                if row.telemetry_provider_id is not None
                else None
            ),
        }
        for row in rows
        if row.project_id is not None
    ]


async def _load_snapshot(
    execution_id: int,
    project_id: int,
    stage: str | None,
    domain_id: int | None,
    domain_code: str | None = None,
) -> dict[str, Any] | None:
    async with open_scoped_session(
        project_id, stage=stage, domain_id=domain_id, domain_code=domain_code
    ) as db:
        record = await db.scalar(
            select(ExecutionRecord)
            .where(ExecutionRecord.id == execution_id)
            .options(noload("*"))
        )
        if record is None:
            return None
        env = (
            await db.scalar(
                select(Environment)
                .where(Environment.id == int(record.environment_id))
                .options(selectinload(Environment.variables))
            )
            if record.environment_id
            else None
        )
        provider = (
            await db.get(TelemetryProvider, int(env.telemetry_provider_id))
            if env is not None and env.telemetry_provider_id
            else None
        )
        turns = list(
            (
                await db.execute(
                    select(TurnTrace)
                    .where(TurnTrace.execution_id == execution_id)
                    .order_by(TurnTrace.turn_index)
                )
            ).scalars().all()
        )
        await hydrate_execution_detail(db, record, turns)
        snapshot = await load_case_snapshot(db, record)
        request_variables = {}
        if isinstance(snapshot, dict):
            request_variables = snapshot.get("request_variables") or {}
        binding = dict(env.telemetry_binding or {}) if env is not None else {}
        secret_values: set[str] = set()
        if env is not None:
            secret_values |= collect_environment_secret_values(env)
        secret_values |= collect_binding_secret_values(binding)
        secret_values |= collect_provider_secret_values(provider)
        # 阶段 A 动态提取的 Token/Cookie 通过加密旁路文件跨进程传递，
        # 阶段 B 写盘前与静态密钥一起注入 ContextVar（P1-05）。
        dynamic_secrets = await trace_store.read_execution_secrets(
            project_id=int(record.project_id),
            ref=record.trace_blob_ref,
            domain_code=domain_code,
            stage=stage,
        )
        secret_values |= dynamic_secrets
        # A3-04：旁路文件存在性同样计入 had_runtime_secrets，避免密钥轮换/损坏时
        # 被当成「无运行期密钥」而错误删除旁路或写入 runtime_secrets_discarded。
        runtime_secrets_present = await trace_store.execution_secrets_exist(
            project_id=int(record.project_id),
            ref=record.trace_blob_ref,
            domain_code=domain_code,
            stage=stage,
        )
        return {
            "record": record,
            "turns": turns,
            "provider": provider,
            "binding": binding,
            "secret_values": secret_values,
            "request_variables": request_variables,
            "trace_ref": record.trace_blob_ref,
            "had_runtime_secrets": bool(dynamic_secrets) or runtime_secrets_present,
            "started_at": record.started_at,
            "finished_at": record.finished_at,
            "trace_uid": record.trace_uid,
            "project_id": int(record.project_id),
            "reclaim_count": int(record.reclaim_count or 0),
        }


def _context_factory(snapshot: dict[str, Any]):
    turns = snapshot["turns"]
    session_id = None
    for turn in reversed(turns):
        if turn.session_id:
            session_id = str(turn.session_id)
            break

    def _factory(client: Any) -> Any:
        # P2-4：异步阶段无法复用执行期的 adapter 内存变量，透传可持久化上下文：
        # 会话号双别名 + 绑定配置显式声明的允许变量（仅标量，避免注入复杂结构）。
        hook_variables: dict[str, Any] = {}
        if session_id:
            hook_variables["conversation_id"] = session_id
            hook_variables["conversationId"] = session_id
        declared = snapshot["binding"].get("hook_variables")
        if isinstance(declared, dict):
            for key, value in declared.items():
                if isinstance(value, (str, int, float, bool)) and str(key).strip():
                    hook_variables.setdefault(str(key), value)
        return telemetry_runner.build_context(
            execution_id=int(snapshot["record"].id),
            trace_uid=str(snapshot["trace_uid"]),
            project_id=int(snapshot["project_id"]),
            session_id=session_id,
            started_at=snapshot["started_at"],
            finished_at=snapshot["finished_at"],
            hook_variables=hook_variables,
            request_variables=snapshot["request_variables"],
            binding_config=snapshot["binding"],
            provider_config=(
                snapshot["provider"].collector_config
                if snapshot["provider"] is not None
                else {}
            ),
            turns=turns,
            http_client=client,
        )

    return _factory


async def _commit_result(
    *,
    execution_id: int,
    project_id: int,
    stage: str | None,
    domain_id: int | None,
    domain_code: str | None = None,
    expected_reclaim_count: int,
    expected_status: str,
    result: Any,
    provider_id: int | None,
    trace_ref: str | None,
    expected_attempts: int | None = None,
    had_runtime_secrets: bool | None = None,
) -> bool:
    """在行锁内核对围栏后写盘并推进调度状态；围栏失配立即丢弃。

    ``expected_attempts`` 同时参与比对，识别 PENDING→PENDING / PARTIAL→PARTIAL
    的并发重入：两个实例都拿到同一快照时，后到者 attempts 已变化，不得重复递增。
    """
    async with trace_store.write_permit(), open_scoped_session(
        project_id, stage=stage, domain_id=domain_id, domain_code=domain_code
    ) as db:
        record = await db.scalar(
            select(ExecutionRecord)
            .where(ExecutionRecord.id == execution_id)
            .with_for_update(skip_locked=True)
            .options(noload("*"))
        )
        if record is None:
            return False
        if (
            int(record.reclaim_count or 0) != expected_reclaim_count
            or str(record.status) == "QUEUED"
            or str(record.telemetry_status) != expected_status
            or (
                expected_attempts is not None
                and int(record.telemetry_attempts or 0) != int(expected_attempts)
            )
        ):
            logger.warning(
                "STALE_TELEMETRY_DISCARDED execution=%s reclaim=%s->%s status=%s->%s attempts=%s->%s",
                execution_id,
                expected_reclaim_count,
                record.reclaim_count,
                expected_status,
                record.telemetry_status,
                expected_attempts,
                record.telemetry_attempts,
            )
            return False
        old_attempts = int(record.telemetry_attempts or 0)
        attempts = old_attempts + 1
        delays = [5.0, 15.0, 45.0, 120.0]
        if provider_id is not None:
            provider = await db.get(TelemetryProvider, int(provider_id))
            if provider is not None and provider.async_retry_delays:
                delays = [float(item) for item in provider.async_retry_delays if float(item) > 0] or delays

        if result.status == "COMPLETE":
            new_status = "ENRICHED"
            next_retry = None
        elif result.status == "PERMANENT_ERROR":
            new_status = "FAILED"
            next_retry = None
        else:
            if old_attempts >= len(delays):
                new_status = "FAILED"
                next_retry = None
            else:
                new_status = "PARTIAL" if result.patches else "PENDING"
                next_retry = now() + timedelta(seconds=delays[min(old_attempts, len(delays) - 1)])

        had_secrets = False
        write_succeeded = False
        if trace_ref:
            # A3-04：旁路文件存在时先显式校验可读性；不可读/解密失败必须 fail-closed：
            # 不写盘（避免未脱敏遥测落盘）、不写 runtime_secrets_discarded、不删除旁路。
            secrets_present = await trace_store.execution_secrets_exist(
                project_id=project_id,
                ref=trace_ref,
                domain_code=domain_code,
                stage=stage,
            )
            sidecar_values: set[str] = set()
            runtime_secrets_unreadable_reason: str | None = None
            if secrets_present:
                try:
                    sidecar_values = await trace_store.read_execution_secrets(
                        project_id=project_id,
                        ref=trace_ref,
                        domain_code=domain_code,
                        stage=stage,
                    )
                except RuntimeSecretsReadError as exc:
                    runtime_secrets_unreadable_reason = f"{exc.reason}: {exc}"
                    logger.warning(
                        "TELEMETRY_RUNTIME_SECRETS_UNREADABLE execution=%s ref=%s reason=%s: %s",
                        execution_id,
                        trace_ref,
                        exc.reason,
                        exc,
                    )
            if had_runtime_secrets is None:
                had_secrets = secrets_present or bool(sidecar_values)
            else:
                had_secrets = bool(had_runtime_secrets) or secrets_present
            if runtime_secrets_unreadable_reason is not None:
                # 与写盘失败同口径消耗重试额度；但绝不落盘未脱敏补丁、不写 discarded、
                # 不删除旁路文件（refresh_guard 因旁路仍存在而持续拒绝重拉）。
                if old_attempts >= len(delays):
                    new_status = "FAILED"
                    next_retry = None
                else:
                    new_status = "PARTIAL" if result.patches else "PENDING"
                    next_retry = now() + timedelta(
                        seconds=delays[min(old_attempts, len(delays) - 1)]
                    )
            else:
                payload = telemetry_runner.patches_to_payload(result.patches)
                # R1-A29：阶段 B 写盘保留/汇总阶段 A 已写入的 track_keys（并集），
                # 避免 telemetry_meta.tracks 被阶段 B 的空补丁清空为 []。
                existing_tracks: set[str] = set()
                try:
                    past = await trace_store.read_execution_trace(
                        project_id=project_id,
                        ref=trace_ref,
                        domain_code=domain_code,
                        stage=stage,
                    )
                    past_telemetry = (past or {}).get("telemetry")
                    if isinstance(past_telemetry, dict):
                        past_meta = past_telemetry.get("telemetry_meta")
                        if isinstance(past_meta, dict) and isinstance(
                            past_meta.get("tracks"), list
                        ):
                            existing_tracks.update(
                                str(key)
                                for key in past_meta["tracks"]
                                if str(key).strip()
                            )
                except Exception:
                    logger.debug(
                        "读取阶段 A telemetry_meta.tracks 失败 execution=%s",
                        execution_id,
                        exc_info=True,
                    )
                stage_b_tracks = {
                    str(key)
                    for patch in result.patches
                    for key in patch.tracks
                    if str(key).strip()
                }
                telemetry_payload = {
                    "provider_id": provider_id,
                    "telemetry_meta": telemetry_runner.result_meta(
                        result,
                        track_keys=sorted(existing_tracks | stage_b_tracks),
                    ),
                    "last_error": result.reason if result.status != "COMPLETE" else None,
                    "attempts": attempts,
                    "status": new_status,
                    "updated_at": datetime.now().isoformat(timespec="seconds"),
                }
                if new_status in {"ENRICHED", "FAILED"}:
                    # R2-P3-3：阶段 B 已收敛，显式清除阶段 A 的补拉标记，
                    # 避免冷盘残留 pending_sync_fallback=True 被后续逻辑误判。
                    telemetry_payload["pending_sync_fallback"] = False
                    # D5-02 / R2-A30：收敛即准备删除动态密钥旁路文件；若本执行确实
                    # 携带过运行期动态密钥，在冷盘根键留下「已丢弃」元数据（不含任何
                    # 密钥值）。只有该标记随 save_execution_trace 成功落盘后才允许删除
                    # 旁路文件，写盘失败必须保留 secrets（由 refresh_guard 兜底保护）。
                    if had_secrets:
                        telemetry_payload["runtime_secrets_discarded"] = True
                payload["telemetry"] = telemetry_payload
                try:
                    await trace_store.save_execution_trace(
                        project_id=project_id,
                        execution_id=execution_id,
                        task_id=record.task_id,
                        trace_ref=trace_ref,
                        payload=payload,
                        merge=True,
                        domain_code=domain_code,
                        stage=stage,
                    )
                    write_succeeded = True
                except TraceStorageError:
                    logger.warning(
                        "遥测异步轨道写盘失败，保持可重试状态 execution=%s",
                        execution_id,
                        exc_info=True,
                    )
                    if old_attempts >= len(delays):
                        new_status = "FAILED"
                        next_retry = None
                    else:
                        new_status = "PARTIAL" if result.patches else "PENDING"
                        next_retry = now() + timedelta(
                            seconds=delays[min(old_attempts, len(delays) - 1)]
                        )
        record.telemetry_status = new_status
        record.telemetry_attempts = attempts
        record.telemetry_next_retry_at = next_retry
        # 阶段二后置冷盘轨迹审计：仅在 ENRICHED 且冷盘落盘后执行，纯诊断绝不覆写 pass_flag/total_score/status
        if new_status == "ENRICHED" and trace_ref:
            try:
                from agent_eval.services.telemetry.trajectory_audit import (
                    audit_telemetry_trajectory,
                )

                merged_cold = await trace_store.read_execution_trace(
                    project_id=project_id,
                    ref=trace_ref,
                    domain_code=domain_code,
                    stage=stage,
                )
                cold_turns = (merged_cold or {}).get("turns") if isinstance(merged_cold, dict) else None
                if isinstance(cold_turns, dict) and cold_turns:
                    turn_orm_rows = (
                        await db.execute(
                            select(TurnTrace)
                            .where(TurnTrace.execution_id == execution_id)
                            .order_by(TurnTrace.turn_index.asc())
                        )
                    ).scalars().all()
                    case_snapshot = await load_case_snapshot(db, record)
                    provider_cfg: dict[str, Any] | None = None
                    if provider_id is not None:
                        prov_obj = await db.get(TelemetryProvider, int(provider_id))
                        if prov_obj is not None and isinstance(prov_obj.collector_config, dict):
                            provider_cfg = prov_obj.collector_config
                    audit = audit_telemetry_trajectory(
                        snapshot=case_snapshot,
                        turn_rows=[
                            {
                                "turn_index": row.turn_index,
                                "final_answer": row.final_answer,
                                "query": row.query,
                            }
                            for row in turn_orm_rows
                        ],
                        cold_turns=cold_turns,
                        pass_flag=record.pass_flag,
                        provider_config=provider_cfg,
                    )
                    record.trajectory_flags = audit.trajectory_flags or None
                    diag = dict(record.diagnostics) if isinstance(record.diagnostics, dict) else {}
                    diag["telemetry_audit"] = audit.to_diagnostics_dict()
                    record.diagnostics = diag
                    for row in turn_orm_rows:
                        t_audit = audit.turn_audits.get(int(row.turn_index))
                        if t_audit is None:
                            continue
                        cp = (
                            dict(row.checkpoint_result)
                            if isinstance(row.checkpoint_result, dict)
                            else {
                                "turn_index": int(row.turn_index),
                                "configured": False,
                                "is_gate": False,
                                "passed": True,
                                "checks": [],
                                "violations": [],
                            }
                        )
                        cp["telemetry_audit"] = t_audit
                        row.checkpoint_result = cp
            except Exception:
                logger.warning(
                    "阶段二冷盘异步轨迹审计失败（已跳过，不影响回填状态） execution=%s",
                    execution_id,
                    exc_info=True,
                )
        await db.commit()
        if new_status == "FAILED":
            try:
                from agent_eval.services.notifications.emitter import (
                    emit_notification_event,
                )

                await emit_notification_event(
                    "telemetry.backfill_failed",
                    project_id=project_id,
                    domain_id=domain_id,
                    stage=stage,
                    resource_type="execution",
                    resource_id=execution_id,
                    title="Telemetry 回填失败",
                    message=(
                        f"执行 #{execution_id} 的外部调用链回填已达到最大重试，"
                        f"已尝试 {attempts} 次"
                    ),
                    level="warning",
                    payload={
                        "execution_id": execution_id,
                        "attempts": attempts,
                        "provider_id": provider_id,
                    },
                )
            except Exception:
                logger.exception("Telemetry 回填失败通知埋点异常（已忽略）")
        if (
            new_status in {"ENRICHED", "FAILED"}
            and trace_ref
            and (write_succeeded or not had_secrets)
        ):
            # P1-05 / R2-A30 / SR-09：收敛后写盘成功（或本无运行期密钥）时清理动态密钥
            # 旁路文件（含空/损坏的孤儿 .secrets.enc）；写盘失败且存在密钥时保留供守卫拒绝重拉。
            await trace_store.delete_execution_secrets(
                project_id=project_id,
                ref=trace_ref,
                domain_code=domain_code,
                stage=stage,
            )
        return True


async def process_execution(candidate: dict[str, Any]) -> bool:
    execution_id = int(candidate["execution_id"])
    project_id = int(candidate["project_id"])
    stage = candidate.get("stage")
    domain_id = candidate.get("domain_id")
    domain_code = candidate.get("domain_code")
    try:
        snapshot = await _load_snapshot(
            execution_id, project_id, stage, domain_id, domain_code=domain_code
        )
    except RuntimeSecretsReadError as exc:
        # A3-04：运行期动态密钥旁路文件存在但不可读/解密失败：按单条可重试失败处理，
        # 不写盘（绝不落盘未脱敏遥测）、不删除旁路文件、不写 runtime_secrets_discarded。
        logger.warning(
            "TELEMETRY_RUNTIME_SECRETS_UNREADABLE execution=%s ref=%s reason=%s: %s",
            execution_id,
            candidate.get("trace_ref"),
            exc.reason,
            exc,
        )
        return await _commit_result(
            execution_id=execution_id,
            project_id=project_id,
            stage=stage,
            domain_id=domain_id,
            domain_code=domain_code,
            expected_reclaim_count=int(candidate["reclaim_count"]),
            expected_status=str(candidate["status"]),
            expected_attempts=int(candidate.get("attempts") or 0),
            result=telemetry_runner.TelemetryCollectResult.retry_later(
                f"运行期密钥旁路文件不可读({exc.reason}): {exc}"[:2000]
            ),
            provider_id=candidate.get("provider_id"),
            trace_ref=None,
        )
    except DecryptionError as exc:
        # AUDIT-051：底座 / 环境密文无法用当前密钥环解密（如 SECRET_KEY 轮换后未配置
        # SECRET_KEY_PREVIOUS）。此前异常直接抛出且 attempts 不增，该记录会每轮被重新
        # 拾取并无限循环报错；现按候选单条跳过并消耗一次重试额度，退避耗尽后收敛 FAILED，
        # 其余候选不受影响。
        logger.warning(
            "TELEMETRY_SECRET_DECRYPT_FAILED execution=%s provider=%s: %s",
            execution_id,
            candidate.get("provider_id"),
            exc,
        )
        return await _commit_result(
            execution_id=execution_id,
            project_id=project_id,
            stage=stage,
            domain_id=domain_id,
            domain_code=domain_code,
            expected_reclaim_count=int(candidate["reclaim_count"]),
            expected_status=str(candidate["status"]),
            expected_attempts=int(candidate.get("attempts") or 0),
            result=telemetry_runner.TelemetryCollectResult.retry_later(
                f"底座密文解密失败: {exc}"[:2000]
            ),
            provider_id=candidate.get("provider_id"),
            trace_ref=None,
        )
    if snapshot is None:
        return False
    # P1-05：阶段 B cron 没有执行器上下文，必须显式注入「环境/底座静态密钥 ∪
    # 阶段 A 动态运行期密钥」，覆盖 _commit_result 的冷盘写盘与错误文本。
    secret_token = current_secret_values_var.set(
        frozenset(snapshot.get("secret_values") or ())
    )
    try:
        return await _process_execution_snapshot(candidate, snapshot)
    finally:
        current_secret_values_var.reset(secret_token)


def is_sync_only_track(provider: Any, binding: dict[str, Any] | None) -> bool:
    """AUDIT-019：判断环境绑定的底座是否只有同步轨道（阶段 B 无异步管线可跑）。

    与 :func:`_process_execution_snapshot` 的 ``generic_async_disabled`` /
    ``binding.async_enabled is False`` 判定同口径，供手工「重拉」决定是否需要
    重新标记 ``pending_sync_fallback``。
    """
    generic_async_disabled = (
        str(getattr(provider, "provider_type", "")).upper() == "GENERIC_HTTP"
        and not bool(
            ((getattr(provider, "collector_config", None) or {}).get("async_detail_pipeline") or {}).get(
                "enabled", False
            )
        )
    )
    return generic_async_disabled or (binding or {}).get("async_enabled") is False


async def mark_pending_sync_fallback(
    *,
    project_id: int,
    execution_id: int,
    task_id: int | None,
    trace_ref: str,
    domain_code: str | None = None,
    stage: str | None = None,
) -> bool:
    """AUDIT-019：手工重拉仅同步轨道的底座时，在冷盘根键标记需要阶段 B 补跑同步回填。

    阶段 B 对「仅同步轨道」的记录默认直接收敛 ENRICHED；只有冷盘带
    ``telemetry.pending_sync_fallback=True`` 才会真正再次请求底座。返回是否写入成功。
    """
    try:
        await trace_store.save_execution_trace(
            project_id=int(project_id),
            execution_id=int(execution_id),
            task_id=task_id,
            trace_ref=trace_ref,
            payload={
                "telemetry": {
                    "pending_sync_fallback": True,
                    "manual_refresh_at": datetime.now().isoformat(timespec="seconds"),
                }
            },
            merge=True,
            domain_code=domain_code,
            stage=stage,
        )
        return True
    except TraceStorageError:
        logger.warning(
            "手工重拉写入 pending_sync_fallback 标记失败 execution=%s", execution_id, exc_info=True
        )
        return False


async def _pending_sync_fallback(
    snapshot: dict[str, Any],
    *,
    domain_code: str | None = None,
    stage: str | None = None,
) -> bool:
    """读取冷盘根键 ``telemetry.pending_sync_fallback``（阶段 A 无异步管线降级标记）。"""
    trace_ref = snapshot.get("trace_ref")
    if not trace_ref:
        return False
    try:
        data = await trace_store.read_execution_trace(
            project_id=int(snapshot["project_id"]),
            ref=str(trace_ref),
            domain_code=domain_code,
            stage=stage,
        )
    except Exception:
        logger.warning("读取 pending_sync_fallback 标记失败", exc_info=True)
        return False
    telemetry = (data or {}).get("telemetry")
    return bool(isinstance(telemetry, dict) and telemetry.get("pending_sync_fallback"))


async def _defer_without_attempt(
    *,
    execution_id: int,
    project_id: int,
    stage: str | None,
    domain_id: int | None,
    domain_code: str | None,
    expected_reclaim_count: int,
    expected_status: str,
) -> bool:
    """Provider 槽位拥塞时顺延本轮调度，**不递增** ``telemetry_attempts``。"""
    async with open_scoped_session(
        project_id, stage=stage, domain_id=domain_id, domain_code=domain_code
    ) as db:
        record = await db.scalar(
            select(ExecutionRecord)
            .where(ExecutionRecord.id == execution_id)
            .with_for_update(skip_locked=True)
            .options(noload("*"))
        )
        if record is None:
            return False
        if (
            int(record.reclaim_count or 0) != int(expected_reclaim_count)
            or str(record.status) == "QUEUED"
            or str(record.telemetry_status) != expected_status
        ):
            return False
        record.telemetry_next_retry_at = now() + timedelta(
            seconds=_defer_delay_seconds(getattr(record, "finished_at", None))
        )
        await db.commit()
        return True


async def _collect_sync_with_slot(
    snapshot: dict[str, Any],
    provider: Any,
    *,
    execution_id: int,
    stage: str | None,
) -> Any | None:
    """阶段 B 补跑 ``collect_session_sync``，受 Provider 槽位保护。

    返回 ``None`` 表示槽位拥塞（调用方必须顺延且不消耗重试次数）。
    """
    holder = build_holder(
        f"telemetry:{settings.worker_id or 'cron'}",
        execution_id,
        int(snapshot.get("reclaim_count") or 0),
    )
    limit = max(1, int(getattr(provider, "max_concurrency", 20) or 20))
    async with provider_slot(
        int(provider.id),
        limit,
        holder,
        timeout_seconds=float(settings.telemetry_async_timeout_seconds),
        wait_seconds=0.0,
    ) as acquired:
        if not acquired:
            return None
        try:
            return await telemetry_runner.collect_session_sync(
                provider,
                _context_factory(snapshot),
                timeout_seconds=float(
                    getattr(provider, "sync_timeout_seconds", 3.0) or 3.0
                ),
            )
        except TelemetryConfigError as exc:
            return telemetry_runner.TelemetryCollectResult.permanent_error(
                f"{type(exc).__name__}: {exc}"[:2000]
            )
        except Exception as exc:
            return telemetry_runner.TelemetryCollectResult.retry_later(
                f"{type(exc).__name__}: {exc}"[:2000]
            )


async def _process_execution_snapshot(
    candidate: dict[str, Any], snapshot: dict[str, Any]
) -> bool:
    execution_id = int(candidate["execution_id"])
    project_id = int(candidate["project_id"])
    stage = candidate.get("stage")
    domain_id = candidate.get("domain_id")
    domain_code = candidate.get("domain_code")
    provider = snapshot["provider"]
    binding = snapshot["binding"]
    fence_kwargs = {
        "expected_reclaim_count": int(candidate["reclaim_count"]),
        "expected_status": str(candidate["status"]),
        # P2-1：并发重入识别——候选快照的 attempts 必须与行锁内当前值一致。
        "expected_attempts": int(candidate.get("attempts") or 0),
        "had_runtime_secrets": bool(snapshot.get("had_runtime_secrets")),
    }
    if provider is None or not bool(getattr(provider, "is_active", False)):
        result = telemetry_runner.TelemetryCollectResult.permanent_error(
            "环境未绑定启用中的 TelemetryProvider"
        )
        return await _commit_result(
            execution_id=execution_id,
            project_id=project_id,
            stage=stage,
            domain_id=domain_id,
            domain_code=domain_code,
            result=result,
            provider_id=getattr(provider, "id", None),
            trace_ref=snapshot["trace_ref"],
            **fence_kwargs,
        )
    generic_async_disabled = (
        str(getattr(provider, "provider_type", "")).upper() == "GENERIC_HTTP"
        and not bool(
            ((getattr(provider, "collector_config", None) or {}).get("async_detail_pipeline") or {}).get(
                "enabled", False
            )
        )
    )
    if generic_async_disabled or binding.get("async_enabled") is False:
        # ARCH-008：阶段 A 因 Provider 槽位拥塞而同步降级的记录，阶段 B 必须
        # 补跑 collect_session_sync，避免未开 async_detail_pipeline 的底座被
        # 直接误标 ENRICHED 导致同步轨道永久丢失。
        # AUDIT-019：手工「重拉」对仅同步轨道的底座同样写入该标记（见
        # refresh_execution_telemetry），因此这里不再空转直接置 ENRICHED。
        if await _pending_sync_fallback(
            snapshot, domain_code=domain_code, stage=stage
        ):
            result = await _collect_sync_with_slot(
                snapshot,
                provider,
                execution_id=execution_id,
                stage=stage,
            )
            if result is None:
                await _defer_without_attempt(
                    execution_id=execution_id,
                    project_id=project_id,
                    stage=stage,
                    domain_id=domain_id,
                    domain_code=domain_code,
                    expected_reclaim_count=int(candidate["reclaim_count"]),
                    expected_status=str(candidate["status"]),
                )
                return True
            return await _commit_result(
                execution_id=execution_id,
                project_id=project_id,
                stage=stage,
                domain_id=domain_id,
                domain_code=domain_code,
                result=result,
                provider_id=int(provider.id),
                trace_ref=snapshot["trace_ref"],
                **fence_kwargs,
            )
        if generic_async_disabled and binding.get("async_enabled") is not False:
            # P2-20：GENERIC_HTTP 底座明确关闭异步管线时，环境侧的
            # async_enabled=True 不能反向强行调用 collect_turns_async，
            # 否则同步轨道已成功也会被插件永久错误收敛为 FAILED。
            logger.warning(
                "底座未启用 async_detail_pipeline，忽略环境 async_enabled=True 并收敛 ENRICHED execution=%s",
                execution_id,
            )
        result = telemetry_runner.TelemetryCollectResult.complete()
        return await _commit_result(
            execution_id=execution_id,
            project_id=project_id,
            stage=stage,
            domain_id=domain_id,
            domain_code=domain_code,
            result=result,
            provider_id=int(provider.id),
            trace_ref=snapshot["trace_ref"],
            **fence_kwargs,
        )
    if not snapshot["turns"]:
        result = telemetry_runner.TelemetryCollectResult.permanent_error("执行无任何轮次")
        return await _commit_result(
            execution_id=execution_id,
            project_id=project_id,
            stage=stage,
            domain_id=domain_id,
            domain_code=domain_code,
            result=result,
            provider_id=int(provider.id),
            trace_ref=snapshot["trace_ref"],
            **fence_kwargs,
        )
    holder = build_holder(
        f"telemetry:{settings.worker_id or 'cron'}",
        execution_id,
        int(candidate.get("attempts") or 0),
    )
    async with provider_slot(
        int(provider.id),
        max(1, int(getattr(provider, "max_concurrency", 20) or 20)),
        holder,
        timeout_seconds=float(settings.telemetry_async_timeout_seconds),
        wait_seconds=0.0,
    ) as acquired:
        if not acquired:
            # 不消耗 telemetry_attempts，带 jitter 顺延，避免单一拥塞底座长期
            # 占满 LIMIT 50 候选窗口导致其他底座饥饿。
            await _defer_without_attempt(
                execution_id=execution_id,
                project_id=project_id,
                stage=stage,
                domain_id=domain_id,
                domain_code=domain_code,
                expected_reclaim_count=int(candidate["reclaim_count"]),
                expected_status=str(candidate["status"]),
            )
            return True
        try:
            result = await telemetry_runner.collect_turns_async(
                provider,
                _context_factory(snapshot),
                timeout_seconds=float(settings.telemetry_async_timeout_seconds),
            )
            if not isinstance(result, telemetry_runner.TelemetryCollectResult):
                # P2-15：插件返回值类型非法直接按永久错误收口，避免无限重试。
                result = telemetry_runner.TelemetryCollectResult.permanent_error(
                    f"插件返回值类型非法: {type(result).__name__}"
                )
        except TelemetryConfigError as exc:
            # P2-8：证书/客户端配置类错误是永久性的，直接 FAILED，不再无意义重试。
            result = telemetry_runner.TelemetryCollectResult.permanent_error(
                f"{type(exc).__name__}: {exc}"[:2000]
            )
        except Exception as exc:
            result = telemetry_runner.TelemetryCollectResult.retry_later(
                f"{type(exc).__name__}: {exc}"[:2000]
            )
    return await _commit_result(
        execution_id=execution_id,
        project_id=project_id,
        stage=stage,
        domain_id=domain_id,
        domain_code=domain_code,
        result=result,
        provider_id=int(provider.id),
        trace_ref=snapshot["trace_ref"],
        **fence_kwargs,
    )


async def run_telemetry_backfill(
    limit: int | None = None, deadline: datetime | None = None
) -> int:
    """扫描到期 PENDING/PARTIAL 记录并回填；返回成功处理条数。

    ARCH-008：阶段 B 按 ``TELEMETRY_BACKFILL_CONCURRENCY``（默认 8，可配置）有界并发，
    受 ``provider_slot`` 与锁截止时间双重保护，提升集中降级后的积压消化速度。
    """
    batch = int(limit or settings.telemetry_backfill_batch_size)
    candidates = await _candidates(batch)
    if not candidates:
        return 0
    concurrency = max(1, int(settings.telemetry_backfill_concurrency))
    semaphore = asyncio.Semaphore(concurrency)

    async def _one(candidate: dict[str, Any]) -> bool:
        # P2-1：单批必须在锁 TTL 内收敛，临近截止不再启动新条目，避免锁过期后并发重入。
        if deadline is not None and now() >= deadline:
            logger.warning(
                "遥测回填达到锁安全窗口，剩余条目下个周期继续 execution=%s",
                candidate.get("execution_id"),
            )
            return False
        async with semaphore:
            if deadline is not None and now() >= deadline:
                return False
            try:
                return await process_execution(candidate)
            except Exception:
                logger.exception(
                    "遥测异步回填失败 execution=%s", candidate.get("execution_id")
                )
                return False

    results = await asyncio.gather(*(_one(item) for item in candidates))
    processed = sum(1 for item in results if item)
    return processed


def backfill_lock_ttl_seconds() -> float:
    """P2-1：按单批最坏耗时推导 Redis 锁 TTL，确保整批处理期间锁不会提前过期。"""
    batch = max(1, int(settings.telemetry_backfill_batch_size))
    per_item = max(1.0, float(settings.telemetry_async_timeout_seconds))
    return max(60.0, batch * per_item + 60.0)


__all__ = [
    "backfill_lock_ttl_seconds",
    "is_sync_only_track",
    "mark_pending_sync_fallback",
    "process_execution",
    "run_telemetry_backfill",
]
