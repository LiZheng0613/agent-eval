"""单用例执行器：单轮 / 静态多轮 / 动态多轮状态机 + 混合裁决。"""

from __future__ import annotations

import asyncio
import difflib
import random
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, NoReturn

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import noload

from agent_eval.core.cache import read_cache
from agent_eval.core.config import settings
from agent_eval.core.context import (
    current_domain_code_var,
    current_project_id_var,
    current_project_stage_var,
    current_secret_values_var,
)
from agent_eval.core.control_store import control_store
from agent_eval.core.event_bus import event_bus
from agent_eval.core.exceptions import TargetApiError, ValidationError
from agent_eval.core.logging import get_logger
from agent_eval.db.base import now
from agent_eval.db.session import SessionLocal, current_project_id
from agent_eval.models.enums import (
    ACTIVE_EXEC_STATUSES,
    ControlState,
    ExecutionSource,
    ExecutionStatus,
    TaskStatus,
    TerminationStatus,
)
from agent_eval.models.execution import ExecutionRecord, JudgeResult, TurnTrace
from agent_eval.models.gold_query import FactResult
from agent_eval.models.task import BatchTask
from agent_eval.models.telemetry_provider import TelemetryProvider
from agent_eval.schemas.case import normalize_request_variables
from agent_eval.schemas.task import ExecutionProgressEvent, TurnTraceOut
from agent_eval.services.adapter.extractor import LARGE_EXTRACT_ERROR
from agent_eval.services.adapter.renderer import format_history, render_prompt
from agent_eval.services.adapter.session import (
    init_session_id,
    resolve_session_mode,
    session_updates_from_response,
)
from agent_eval.services.adapter.target_api import TargetApiAdapter, TargetResponse
from agent_eval.services.capability.placeholders import redact_secrets
from agent_eval.services.case_workbench.exec_stats import refresh_case_execution_stat
from agent_eval.services.engine.context import ExecutionContext, load_execution_context
from agent_eval.services.engine.error_policy import (
    ERROR_KIND_ENV,
    ERROR_KIND_GRADING_UNVERIFIED,
    ERROR_KIND_JUDGE_UNAVAILABLE,
    classify_exception,
)
from agent_eval.services.engine.judge import (
    JudgeOutcome,
    TurnGradeOutcome,
    build_judge_variables,
    run_judges,
    run_static_multi_turn_judges,
)
from agent_eval.services.engine.rule_evaluator import (
    RuleResult,
    evaluate_rules,
    merge_rule_results,
)
from agent_eval.services.engine.self_check import (
    SelfCheckResult,
    run_self_check,
)
from agent_eval.services.llm.client import LLMClient
from agent_eval.services.llm.retry import chat_json
from agent_eval.services.storage.trace_store import (
    HEAVY_TRACE_FIELDS,
    RuntimeSecretsReadError,
    TraceFileRef,
    TraceFileStore,
    TraceStorageError,
    trace_store,
)
from agent_eval.services.telemetry import runner as telemetry_runner
from agent_eval.services.telemetry.secret_scope import collect_provider_secret_values
from agent_eval.services.telemetry.slot import build_holder, provider_slot

logger = get_logger(__name__)


async def _refresh_exec_stat_quietly(
    db: AsyncSession,
    *,
    project_id: int | None,
    case_id: int,
    environment_id: int | None,
    commit: bool = True,
) -> None:
    """ARCH-010：执行终态后重算读模型，统计异常不得阻塞主链路。

    ``asyncio.CancelledError`` 继承 ``BaseException``，不能被这里吞掉，以便
    Worker 正常响应取消信号。``commit=False`` 时用 savepoint 隔离，保证统计
    失败不会回滚已经写好的执行终态。
    """
    if project_id is None:
        return
    try:
        if commit:
            await refresh_case_execution_stat(
                db,
                project_id=int(project_id),
                case_id=int(case_id),
                environment_id=environment_id,
            )
        else:
            async with db.begin_nested():
                await refresh_case_execution_stat(
                    db,
                    project_id=int(project_id),
                    case_id=int(case_id),
                    environment_id=environment_id,
                    commit=False,
                )
    except Exception:
        logger.warning(
            "ARCH-010 执行态读模型刷新失败 case=%s project=%s",
            case_id,
            project_id,
            exc_info=True,
        )
        if commit:
            try:
                await db.rollback()
            except Exception:
                logger.warning("ARCH-010 读模型刷新失败后回滚也失败", exc_info=True)

DEFAULT_PERSONA = "你是一名真实的企业财务人员，说话口语化，关注金额、笔数与账期明细。"


def _runtime_variables(
    case_vars: dict[str, Any] | None,
    execution_id: int,
    progress: _RunProgress | None,
    turn_index: int,
    *,
    turn_vars: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """构造单轮请求变量：合并用例变量与轮级变量覆写，并注入保留幂等键。

    优先级：运行时变量 > turn_vars > case_vars。
    格式：``exec-{execution_id}-r{reclaim_count}-t{turn_index}``；故障接管重跑时
    ``reclaim_count`` 变化，下游有写副作用/计费扣减类 Agent 可据此实现幂等。
    """
    variables: dict[str, Any] = dict(case_vars or {})
    if isinstance(turn_vars, dict) and turn_vars:
        variables.update(normalize_request_variables(turn_vars) or {})
    reclaim = int(progress.reclaim_count or 0) if progress is not None else 0
    variables["idempotency_key"] = (
        f"exec-{int(execution_id)}-r{reclaim}-t{int(turn_index)}"
    )
    return variables


def _validate_simulator_payload(data: dict[str, Any]) -> str | None:
    """校验用户模拟器输出契约：终态（GOAL_ACHIEVED / GIVE_UP）不强制要求 query。"""
    status = str(data.get("status") or "CONTINUE").upper()
    if status not in {"CONTINUE", "GOAL_ACHIEVED", "GIVE_UP"}:
        return f"status 非法: {status!r}（仅允许 CONTINUE / GOAL_ACHIEVED / GIVE_UP）"
    if "thought" not in data and "status" not in data:
        return "缺少 thought / status 字段"
    # R1-A26：CONTINUE 必须携带非空字符串 query，坏输出触发 JSON 纠错重试，
    # 而不是通过校验后在主循环被当成 GIVE_UP 提前结束。
    if status == "CONTINUE":
        query = data.get("query")
        if not isinstance(query, str) or not query.strip():
            return "status=CONTINUE 时必须提供非空字符串 query"
    return None


@dataclass(frozen=True)
class _ExecutionFence:
    """用例级租约围栏（P0-03）。"""

    worker_id: str
    reclaim_count: int


class LeaseLostError(RuntimeError):
    """用例级租约已易主 / 任务已终止：当前执行的所有结果必须丢弃（STALE_RESULT_DISCARDED）。"""


@dataclass
class _RunProgress:
    """追踪执行过程中已落库的轮次与已消耗 token，便于异常/取消时一并持久化。"""

    turns_used: int = 0
    simulator_tokens: int = 0
    judge_tokens: int = 0
    task_id: int | None = None
    trace_ref: str | None = None
    # 用例级围栏：Worker 队列模式下由抢占时写入的 (claimed_by_worker_id, reclaim_count)
    # 构成；reclaim_count 每次孤儿回收单调递增，天然充当 fencing token。
    fence: _ExecutionFence | None = None
    # 当前租约代数（用于模板运行时幂等键 exec-{id}-r{reclaim}-t{turn}）。
    reclaim_count: int = 0
    # R1-A27：本执行是否曾携带运行期动态密钥（阶段 A 收口删除旁路文件时写冷盘标记）。
    has_runtime_secrets: bool = False


_INLINE_FENCE_STATUSES = frozenset(
    {ExecutionStatus.RUNNING.value, ExecutionStatus.PENDING.value}
)


def _fence_holds(record: ExecutionRecord, fence: _ExecutionFence | None) -> bool:
    """判断当前执行是否仍有权写入该执行记录。

    * 队列模式：必须是 RUNNING、同一 Worker 且 ``reclaim_count`` 未变（未被回收重排）；
    * 内联模式：仅要求仍处于 RUNNING/PENDING（ABORTED 为不可逆终态）。
    """
    status = str(record.status)
    if fence is None:
        return status in _INLINE_FENCE_STATUSES
    return (
        status == ExecutionStatus.RUNNING.value
        and str(record.claimed_by_worker_id or "") == fence.worker_id
        and int(record.reclaim_count or 0) == fence.reclaim_count
    )


def _json_value(value: Any) -> Any:
    """把判分结果中的非 JSON 原生对象降级为字符串，避免落库失败。"""
    if value is None or isinstance(value, dict | list | str | int | float | bool):
        return value
    return str(value)


def _legacy_rules_enabled(snapshot: dict[str, Any]) -> bool:
    """规则硬校验与答案契约判分互斥：仅 4 维评分（LEGACY）模式执行。"""
    return str(snapshot.get("grading_mode") or "LEGACY") != "ANSWER_CONTRACT"


# 执行阶段：前端据此展示「等待 Agent / 模拟用户 / 裁判 / 自检」，不触发数据拉取。
PHASE_AGENT = "AGENT"
PHASE_SIMULATOR = "SIMULATOR"
PHASE_JUDGING = "JUDGING"
PHASE_SELF_CHECK = "SELF_CHECK"


async def _publish_execution_event(
    execution_id: int,
    *,
    event_type: str,
    status: str,
    **fields: Any,
) -> None:
    """向执行详情页推送增量事件。

    事件推送失败只记日志，不能影响用例执行本身；事件总线没有订阅者时
    也几乎零成本，因此调试/脚本执行可以无脑调用。
    """
    try:
        payload = ExecutionProgressEvent(
            type=event_type,
            execution_id=execution_id,
            status=status,
            timestamp=datetime.now(),
            **fields,
        ).model_dump(mode="json", exclude_none=True)
        await event_bus.publish_execution(
            execution_id, payload, project_id=current_project_id_var.get()
        )
    except Exception:
        logger.debug("执行事件推送失败 execution=%s", execution_id, exc_info=True)


@dataclass
class ConversationResult:
    records: list[dict[str, Any]] = field(default_factory=list)
    termination: str = TerminationStatus.COMPLETED
    rule_result: dict[str, Any] | None = None
    simulator_tokens: int = 0
    notes: list[str] = field(default_factory=list)
    fail_fast_aborted: bool = False


@dataclass
class RunOutcome:
    status: str
    pass_flag: bool
    total_score: float | None
    termination_status: str
    turns_used: int
    latency_ms: float
    ttft_ms: float | None
    simulator_tokens: int
    judge_tokens: int
    rule_result: dict[str, Any] | None
    judge_result: dict[str, Any] | None
    judges: list[JudgeOutcome]
    error_message: str | None = None
    # ---- 静态多轮逐轮裁决结果（其他用例形态为空）----
    turn_grades: list[TurnGradeOutcome] = field(default_factory=list)
    # ---- 多轮在线检查点与首次失守轮次（阶段一即时判分）----
    turn_checkpoints: dict[int, dict[str, Any]] = field(default_factory=dict)
    first_error_turn: int | None = None
    # ---- 答案契约判分（仅 ANSWER_CONTRACT 填充）----
    grading_mode: str | None = None
    answer_grading: dict[str, Any] | None = None
    fact_results: list[dict[str, Any]] | None = None
    diagnostics: dict[str, Any] | None = None
    lucky_pass: bool | None = None
    root_cause: str | None = None
    grader_version: str | None = None
    as_of: str | None = None
    # ---- 失败追问自检（LLM 裁决失败后追问被测 Agent 的结论）----
    self_check: SelfCheckResult | None = None
    # ---- 执行级错误分类（ENV / LLM / BUSINESS / *_UNVERIFIED / JUDGE_UNAVAILABLE）----
    error_kind: str | None = None
    # ---- ARCH-006 外部调用链异步回填调度状态 ----
    telemetry_status: str = "NONE"
    telemetry_attempts: int = 0
    telemetry_next_retry_at: datetime | None = None


def _redact_judge_outcome(judge: JudgeOutcome, secrets: set[str] | frozenset[str]) -> JudgeOutcome:
    """P1-04：裁判结果全字段脱敏（Prompt/原始响应/理由/标签/维度）。"""
    judge.model_name = redact_secrets(judge.model_name, secrets)
    judge.reason = redact_secrets(judge.reason, secrets)
    judge.raw_response = redact_secrets(judge.raw_response, secrets)
    judge.judge_prompt = redact_secrets(judge.judge_prompt, secrets)
    judge.error_tags = redact_secrets(judge.error_tags, secrets)
    judge.policy_notes = redact_secrets(judge.policy_notes, secrets)
    judge.dimension_scores = redact_secrets(judge.dimension_scores, secrets)
    return judge


def _redact_turn_grade(
    grade: TurnGradeOutcome, secrets: set[str] | frozenset[str]
) -> TurnGradeOutcome:
    """P1-04：轮次级裁决结果落库前纵深脱敏。"""
    return replace(
        grade,
        reason=redact_secrets(grade.reason, secrets),
        error_tags=redact_secrets(grade.error_tags, secrets),
        dimension_scores=redact_secrets(grade.dimension_scores, secrets),
        policy_notes=redact_secrets(grade.policy_notes, secrets),
        errors=redact_secrets(grade.errors, secrets),
    )


class CaseExecutor:
    """执行单条用例并完整落库（执行记录 + 轮次轨迹 + 裁判明细）。"""

    async def execute(
        self,
        *,
        case_id: int,
        case_version: int,
        snapshot: dict[str, Any],
        task_id: int | None = None,
        source: str = ExecutionSource.BATCH,
        environment_id: int | None = None,
        attempt_no: int = 1,
        enable_self_check: bool = False,
        on_started: Callable[[int], Awaitable[None]] | None = None,
        execution_id: int | None = None,
        claimed_worker_id: str | None = None,
        expected_reclaim_count: int | None = None,
        yield_event: asyncio.Event | None = None,
        timeout_event: asyncio.Event | None = None,
    ) -> int:
        """执行单条用例。

        ``execution_id`` / ``claimed_worker_id`` 由 Worker 队列路径传入：复用抢占的
        QUEUED 占位行，并以 ``(claimed_by_worker_id, reclaim_count)`` 作为围栏；
        租约被回收或任务已终止后，晚到的结果一律丢弃（``LeaseLostError``）。
        ``expected_reclaim_count`` 由队列抢占时透传，在接管行锁内强制比对，
        消除 claim_batch 到 _adopt_execution 之间的代际错位窗口。
        ``timeout_event``（AUDIT-006）由队列在硬超时取消前置位：执行器据此跳过
        ABORTED 收口，终态由队列在行锁释放后统一落 ERROR(HARD_TIMEOUT)。
        """
        # 任务显式指定环境时，把它固化进本次执行快照，确保快照/轨迹与实际请求一致；
        # 未指定时保留用例自身绑定，由用例快照决定。
        if environment_id is not None:
            snapshot = {**snapshot, "environment_id": environment_id}
        # 兼容历史快照里的数字型请求变量：执行与落库前统一转成字符串。
        if snapshot.get("request_variables") is not None:
            snapshot = {
                **snapshot,
                "request_variables": normalize_request_variables(
                    snapshot.get("request_variables")
                ),
            }
        progress = _RunProgress(task_id=task_id, trace_ref=None)
        if expected_reclaim_count is not None:
            progress.reclaim_count = max(0, int(expected_reclaim_count))
        if execution_id is None:
            execution_id, trace_ref = await self._create_execution(
                case_id=case_id,
                case_version=case_version,
                snapshot=snapshot,
                task_id=task_id,
                source=source,
                environment_id=environment_id,
                attempt_no=attempt_no,
            )
        else:
            trace_ref = await self._adopt_execution(
                execution_id=execution_id,
                case_version=case_version,
                snapshot=snapshot,
                task_id=task_id,
                source=source,
                environment_id=environment_id,
                attempt_no=attempt_no,
                claimed_worker_id=claimed_worker_id,
                expected_reclaim_count=expected_reclaim_count,
                progress=progress,
            )
        wall_started = time.perf_counter()
        adapter: TargetApiAdapter | None = None
        secret_token = None
        progress.trace_ref = trace_ref
        try:
            async with SessionLocal() as db:
                ctx = await load_execution_context(
                    db, snapshot, default_environment_id=environment_id
                )
            secret_token = current_secret_values_var.set(
                frozenset(ctx.env.secret_values)
            )
            await self._bind_environment(
                execution_id, ctx.env.id, fence=progress.fence
            )
            if on_started is not None:
                # 执行记录已落库、环境已绑定：此刻推送「开始执行」事件，
                # 批量任务详情页可以立刻插入一条 RUNNING 用例。
                try:
                    await on_started(execution_id)
                except Exception:
                    logger.debug(
                        "执行开始事件回调失败 execution=%s", execution_id, exc_info=True
                    )
            adapter = TargetApiAdapter(ctx.env)
            case_type = snapshot.get("case_type") or "SINGLE"

            if case_type == "SINGLE":
                conversation = await self._run_single(
                    adapter, snapshot, execution_id, progress
                )
            elif case_type == "STATIC_MULTI":
                conversation = await self._run_static(
                    adapter, snapshot, execution_id, progress
                )
            elif case_type == "DYNAMIC_MULTI":
                conversation = await self._run_dynamic(
                    adapter, snapshot, execution_id, ctx, progress
                )
            else:
                raise ValidationError(f"不支持的用例类型: {case_type}")

            # P1-04：主对话/流式全部返回后再兜底合并一次；逐轮写盘与失败收口
            # 由 _merge_runtime_secrets 在各自写库/推事件前提前注入。
            self._merge_runtime_secrets(adapter)
            await self._persist_runtime_secrets(
                adapter, ctx, execution_id, progress
            )

            wall_ms = round((time.perf_counter() - wall_started) * 1000, 2)
            await _publish_execution_event(
                execution_id,
                event_type="phase",
                status="RUNNING",
                phase=PHASE_JUDGING,
            )
            outcome = await self._complete(ctx, snapshot, conversation, wall_ms)
            progress.judge_tokens = outcome.judge_tokens
            if (
                enable_self_check
                and outcome.pass_flag is False
                and outcome.status != ExecutionStatus.ERROR.value
            ):
                # 只有判失败才会追问（未验证 / 裁判不可用的 ERROR 不追问）；先推阶段提示，避免页面在自检期间像卡住。
                await _publish_execution_event(
                    execution_id,
                    event_type="phase",
                    status="RUNNING",
                    phase=PHASE_SELF_CHECK,
                )
                # 失败追问自检：LLM 裁决判失败时在同一会话追问被测 Agent。
                # 自检自身的异常不回滚执行结果，仅记录为自检失败。
                try:
                    outcome.self_check = await run_self_check(
                        adapter=adapter,
                        prompt=ctx.self_check_prompt,
                        template_code=ctx.self_check_template_code,
                        template_name=ctx.self_check_template_name,
                        template_version=ctx.self_check_prompt_version,
                        snapshot=snapshot,
                        turn_records=conversation.records,
                        judge_result=outcome.judge_result,
                        judges=outcome.judges,
                        fact_results=outcome.fact_results,
                        rule_result=outcome.rule_result,
                        total_score=outcome.total_score or 0.0,
                        pass_threshold=ctx.pass_threshold,
                        status=outcome.status,
                        termination_status=outcome.termination_status,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    safe_error = redact_secrets(
                        f"{type(exc).__name__}: {exc}", current_secret_values_var.get()
                    )
                    logger.error(
                        "追问自检执行失败 execution=%s error=%s",
                        execution_id,
                        safe_error,
                    )
                    outcome.self_check = SelfCheckResult.failed(
                        safe_error,
                        trigger="自检追问调用异常",
                        template_code=ctx.self_check_template_code,
                        template_name=ctx.self_check_template_name,
                        template_version=ctx.self_check_prompt_version,
                    )
            # P1-04：自检追问本身也可能刷新 Cookie/Token，收口写库前再合并一次，
            # 确保 _finalize 对裁判/自检 JSON 的脱敏使用最新运行期全集。
            self._merge_runtime_secrets(adapter)
            # ARCH-006 阶段 A：主对话与判分已完成，低超时尝试同步轨道；失败绝不影响终态。
            await self._run_telemetry_sync(
                adapter=adapter,
                ctx=ctx,
                snapshot=snapshot,
                conversation=conversation,
                outcome=outcome,
                execution_id=execution_id,
                progress=progress,
            )
            await self._finalize(execution_id, outcome, ctx, progress=progress)
        except asyncio.CancelledError:
            if yield_event is not None and yield_event.is_set():
                # R2-P2-1：slot-loss YIELD 的取消是「让回」而非终止，
                # 不得写 ABORTED；由队列 wrapper 按围栏回滚为 QUEUED。
                logger.warning(
                    "执行因槽位丢失让出 execution=%s，交由队列回滚 QUEUED",
                    execution_id,
                )
                raise
            if timeout_event is not None and timeout_event.is_set():
                # AUDIT-006：硬超时取消——不在此处写 ABORTED，让持有的行锁随
                # session 回滚立即释放，由队列统一落 ERROR(HARD_TIMEOUT)。
                logger.warning(
                    "执行因硬超时被取消 execution=%s，交由队列收口 ERROR(HARD_TIMEOUT)",
                    execution_id,
                )
                raise
            logger.warning("执行被取消 execution=%s", execution_id)
            wall_ms = round((time.perf_counter() - wall_started) * 1000, 2)
            try:
                await asyncio.shield(
                    self._mark_aborted(
                        execution_id,
                        turns_used=progress.turns_used,
                        latency_ms=wall_ms,
                        simulator_tokens=progress.simulator_tokens,
                        judge_tokens=progress.judge_tokens,
                        progress=progress,
                    )
                )
            except Exception as exc:
                self._merge_runtime_secrets(adapter)
                safe_error = redact_secrets(
                    f"{type(exc).__name__}: {exc}", current_secret_values_var.get()
                )
                logger.error(
                    "取消收口写库失败 execution=%s error=%s",
                    execution_id,
                    safe_error,
                )
            raise
        except LeaseLostError:
            # 租约已回收 / 任务已终止：不写终态、不推事件，结果直接丢弃。
            logger.warning(
                "STALE_RESULT_DISCARDED execution=%s worker=%s",
                execution_id,
                claimed_worker_id,
            )
        except Exception as exc:
            # P3：先合并本执行已拿到的运行期密钥，再以脱敏后的消息记录结构化
            # 日志，避免异常体回显的 Token/静态凭据明文进入 stderr。
            self._merge_runtime_secrets(adapter)
            secrets = current_secret_values_var.get()
            safe_error = redact_secrets(f"{type(exc).__name__}: {exc}", secrets)
            logger.error(
                "用例执行失败 execution=%s error=%s", execution_id, safe_error
            )
            wall_ms = round((time.perf_counter() - wall_started) * 1000, 2)
            # P1-04：单轮/流式中断时也必须在写 error_message 与 status SSE 前
            # 合并本执行已经拿到的运行期 Token/Cookie，否则错误体回显会明文入库。
            await self._mark_error(
                execution_id,
                exc,
                turns_used=progress.turns_used,
                latency_ms=wall_ms,
                simulator_tokens=progress.simulator_tokens,
                judge_tokens=progress.judge_tokens,
                progress=progress,
            )
        finally:
            if secret_token is not None:
                current_secret_values_var.reset(secret_token)
            if adapter is not None:
                # aclose 可能被二次取消打断；mTLS 临时目录含私钥，必须
                # 无条件清理，用 try/finally 保证 close() 不被跳过。
                try:
                    await adapter.aclose()
                finally:
                    adapter.close()
        return execution_id

    def _merge_runtime_secrets(self, adapter: TargetApiAdapter | None) -> None:
        """把本执行当前已提取的运行期 Token/Cookie 并入脱敏 ContextVar（P1-04）。

        必须在任何 ``_save_turn`` / ``_mark_error`` / SSE 推送之前调用；多次调用
        是幂等的，最终由 ``execute()`` 的 ``finally`` 重置回环境初始值。
        """
        if adapter is None:
            return
        values = adapter.sensitive_values
        if not values:
            return
        current = current_secret_values_var.get()
        merged = frozenset(current | values)
        if merged != current:
            current_secret_values_var.set(merged)

    @staticmethod
    def _merge_provider_secrets(provider: TelemetryProvider | None):
        """阶段 A 与阶段 B 对齐：把底座自身 auth/collector 凭据并入脱敏集合。

        返回 ContextVar token 供调用方在 ``finally`` 复位；无新值时返回 ``None``。
        底座若在阶段 A 遥测数据中回显自身 auth 凭据，也能被脱敏。
        """
        if provider is None:
            return None
        try:
            values = collect_provider_secret_values(provider)
        except Exception as exc:
            # 阶段 A 遥测为旁路能力，底座密文损坏等异常绝不能阻断判分。
            logger.warning(
                "阶段 A 底座密钥收集失败，跳过脱敏合并 provider=%s error=%s",
                getattr(provider, "id", None),
                type(exc).__name__,
            )
            return None
        if not values:
            return None
        merged = frozenset(current_secret_values_var.get() | values)
        return current_secret_values_var.set(merged)

    async def _persist_runtime_secrets(
        self,
        adapter: TargetApiAdapter | None,
        ctx: ExecutionContext,
        execution_id: int,
        progress: _RunProgress | None,
    ) -> None:
        """阶段 A 结束后把动态运行期密钥加密暂存到冷盘旁路文件（P1-05）。

        仅绑定遥测底座且存在 trace_ref 时落盘；阶段 B 收敛为 ENRICHED/FAILED
        或维护清理时自动删除，绝不进入 PostgreSQL / ``.json.zst`` / API 返回体。
        """
        if adapter is None or not getattr(ctx.env, "telemetry_provider_id", None):
            return
        values = adapter.sensitive_values
        if not values:
            return
        if progress is not None:
            progress.has_runtime_secrets = True
        project_id = current_project_id()
        trace_ref = progress.trace_ref if progress is not None else None
        if project_id is None or not trace_ref:
            return
        try:
            await trace_store.write_execution_secrets(
                project_id=int(project_id),
                ref=trace_ref,
                values=values,
                domain_code=current_domain_code_var.get(),
                stage=current_project_stage_var.get(),
            )
        except Exception:
            logger.warning(
                "运行期密钥旁路文件写入失败 execution=%s", execution_id, exc_info=True
            )

    # ------------------------------------------------------------------ #
    # 三种用例形态
    # ------------------------------------------------------------------ #
    @staticmethod
    def _raise_empty_answer_error(
        response: TargetResponse, *, turn_index: int
    ) -> NoReturn:
        """被测接口未返回有效模型回答时中止执行并标记为可重试环境异常。"""
        extraction = (
            (response.response_payload or {}).get("extraction")
            if isinstance(response.response_payload, dict)
            else None
        )
        answer_trace = (
            extraction.get("final_answer") if isinstance(extraction, dict) else None
        )
        if (
            isinstance(answer_trace, dict)
            and answer_trace.get("error") == LARGE_EXTRACT_ERROR
        ):
            raise TargetApiError(
                f"第 {turn_index} 轮响应过大，final_answer 提取规则被安全策略拒绝",
                retryable=False,
            )
        status_hint = (
            f"（HTTP {response.status_code}）"
            if response.status_code is not None
            else ""
        )
        raise TargetApiError(
            f"第 {turn_index} 轮被测接口未返回模型结果{status_hint}，已跳过裁判并按环境异常重试",
            retryable=True,
        )

    @staticmethod
    def _has_any_answer(records: list[dict[str, Any]]) -> bool:
        """检查对话记录中是否存在至少一条非空模型回答。"""
        return any(str(item.get("final_answer") or "").strip() for item in records)

    async def _persist_turn_or_raise(
        self,
        *,
        adapter: TargetApiAdapter,
        execution_id: int,
        progress: _RunProgress | None,
        turn_index: int,
        query: str,
        input_source: str,
        response: TargetResponse,
        session_id: str | None,
        rules_enabled: bool,
        expected_rules: Any,
        extra_fields: dict[str, Any] | None = None,
        turns_used_override: int | None = None,
    ) -> tuple[dict[str, Any], RuleResult | None]:
        """落盘单轮轨迹并校验模型是否返回有效结果；为空时保留轨迹并抛环境异常。"""
        has_answer = bool((response.final_answer or "").strip())
        rule = (
            evaluate_rules(response.final_answer, expected_rules)
            if has_answer and rules_enabled
            else None
        )
        record = self._build_record(
            turn_index, query, input_source, response, rule, session_id=session_id
        )
        if extra_fields:
            record.update(extra_fields)
        self._merge_runtime_secrets(adapter)
        await self._save_turn(execution_id, record, progress=progress)
        if progress is not None:
            progress.turns_used = (
                turns_used_override if turns_used_override is not None else turn_index
            )
        if not has_answer:
            self._raise_empty_answer_error(response, turn_index=turn_index)
        return record, rule

    async def _run_single(
        self,
        adapter: TargetApiAdapter,
        snapshot: dict[str, Any],
        execution_id: int,
        progress: _RunProgress | None = None,
    ) -> ConversationResult:
        query = (snapshot.get("query") or "").strip()
        if not query:
            raise ValidationError("单轮用例缺少 query")
        case_vars = snapshot.get("request_variables") or {}
        mode = resolve_session_mode(adapter.env.session_mode)
        session_id = init_session_id(mode, execution_id)
        await _publish_execution_event(
            execution_id,
            event_type="phase",
            status="RUNNING",
            phase=PHASE_AGENT,
            turn_index=1,
        )
        response = await adapter.chat(
            query,
            session_id=session_id,
            extra_variables=_runtime_variables(case_vars, execution_id, progress, 1),
        )
        effective_session = session_updates_from_response(
            mode, session_id, response.session_id
        )
        record, rule = await self._persist_turn_or_raise(
            adapter=adapter,
            execution_id=execution_id,
            progress=progress,
            turn_index=1,
            query=query,
            input_source="STATIC",
            response=response,
            session_id=effective_session,
            rules_enabled=_legacy_rules_enabled(snapshot),
            expected_rules=snapshot.get("expected_rules"),
            turns_used_override=1,
        )
        return ConversationResult(
            records=[record],
            termination=TerminationStatus.COMPLETED,
            rule_result=rule.to_dict() if rule else None,
        )

    async def _run_static(
        self,
        adapter: TargetApiAdapter,
        snapshot: dict[str, Any],
        execution_id: int,
        progress: _RunProgress | None = None,
    ) -> ConversationResult:
        turns: list[dict[str, Any]] = snapshot.get("turns") or []
        if not turns:
            raise ValidationError("静态多轮用例缺少 turns")
        fail_fast = bool(snapshot.get("fail_fast"))
        rules_enabled = _legacy_rules_enabled(snapshot)
        history: list[dict[str, str]] = []
        case_vars = snapshot.get("request_variables") or {}
        session_mode = resolve_session_mode(adapter.env.session_mode)
        session_id: str | None = init_session_id(session_mode, execution_id)
        records: list[dict[str, Any]] = []
        rules: list[RuleResult] = []
        notes: list[str] = []
        fail_fast_aborted = False

        for index, turn in enumerate(turns, start=1):
            query = (turn.get("query") or "").strip()
            if not query:
                raise ValidationError(f"第 {index} 轮缺少 query")
            await _publish_execution_event(
                execution_id,
                event_type="phase",
                status="RUNNING",
                phase=PHASE_AGENT,
                turn_index=index,
            )
            response = await adapter.chat(
                query,
                session_id=session_id,
                history=history,
                extra_variables=_runtime_variables(
                    case_vars,
                    execution_id,
                    progress,
                    index,
                    turn_vars=turn.get("turn_vars") if isinstance(turn, dict) else None,
                ),
            )
            session_id = session_updates_from_response(
                session_mode, session_id, response.session_id
            )
            record, rule = await self._persist_turn_or_raise(
                adapter=adapter,
                execution_id=execution_id,
                progress=progress,
                turn_index=index,
                query=query,
                input_source="STATIC",
                response=response,
                session_id=session_id,
                rules_enabled=rules_enabled,
                expected_rules=turn.get("expected_rules"),
                turns_used_override=len(records) + 1,
            )
            records.append(record)
            if rule is not None:
                rules.append(rule)
            history.append({"role": "user", "content": query})
            history.append({"role": "assistant", "content": response.final_answer})
            if rules_enabled and fail_fast and rule and rule.checks and not rule.passed:
                notes.append(f"第 {index} 轮规则校验失败，触发 fail_fast 中断")
                fail_fast_aborted = True
                break

        merged: RuleResult | None = None
        if rules_enabled:
            session_result: RuleResult | None = None
            session_expected = snapshot.get("session_expected") or {}
            session_rules = (
                session_expected.get("expected_rules")
                if isinstance(session_expected, dict)
                else None
            )
            if (
                not fail_fast_aborted
                and isinstance(session_rules, dict)
                and session_rules
                and records
            ):
                combined_answer = "\n".join(
                    str(item.get("final_answer") or "") for item in records
                )
                session_result = evaluate_rules(combined_answer, session_rules)
            merged = merge_rule_results(rules, session_result=session_result)
        return ConversationResult(
            records=records,
            termination=TerminationStatus.COMPLETED,
            rule_result=merged.to_dict() if merged else None,
            notes=notes,
            fail_fast_aborted=fail_fast_aborted,
        )

    async def _run_dynamic(
        self,
        adapter: TargetApiAdapter,
        snapshot: dict[str, Any],
        execution_id: int,
        ctx: ExecutionContext,
        progress: _RunProgress | None = None,
    ) -> ConversationResult:
        if ctx.simulator_model is None:
            raise ValidationError("动态多轮用例未配置可用的模拟器模型")
        max_turns = int(snapshot.get("max_turns") or 5)
        max_turns = max(1, min(max_turns, settings.max_turns_hard_limit))
        hidden_items: list[dict[str, Any]] = snapshot.get("hidden_context") or []
        released_keys: set[str] = set()
        history: list[dict[str, str]] = []
        case_vars = snapshot.get("request_variables") or {}
        session_mode = resolve_session_mode(adapter.env.session_mode)
        session_id: str | None = init_session_id(session_mode, execution_id)
        records: list[dict[str, Any]] = []
        rules: list[RuleResult] = []
        rules_enabled = _legacy_rules_enabled(snapshot)
        simulator_tokens = 0
        termination: str | None = None
        previous_query: str | None = None
        notes: list[str] = []
        terminate_keywords = [
            str(item) for item in ((snapshot.get("terminate_conditions") or {}).get("keywords") or [])
        ]

        async def _ask_simulator(turn_no: int) -> tuple[dict[str, Any], str, int, int]:
            # P1-04 同类（阻断 C）：上一轮 Target 回复已写入 history，可能回显
            # pre_hook 动态 Token / Jar Cookie / 静态模板凭据。每轮询问模拟器前
            # 先合并运行期密钥，再对注入文本统一脱敏；history 原文仍原样传给
            # 被测系统，不改变被测会话语义。
            self._merge_runtime_secrets(adapter)
            secrets = current_secret_values_var.get()
            last_assistant_reply = next(
                (
                    str(msg.get("content") or "")
                    for msg in reversed(history)
                    if str(msg.get("role") or "").lower() == "assistant"
                ),
                "",
            )
            case_tags = snapshot.get("tags") or []
            variables = {
                "persona_description": redact_secrets(
                    snapshot.get("persona_description") or DEFAULT_PERSONA, secrets
                ),
                "user_goal": redact_secrets(snapshot.get("user_goal") or "", secrets),
                "hidden_context": redact_secrets(
                    self._format_hidden(hidden_items, released_keys), secrets
                ),
                "current_turn": turn_no,
                "max_turns": max_turns,
                "remaining_turns": max(0, max_turns - turn_no),
                "is_first_turn": turn_no == 1,
                "is_last_turn": turn_no >= max_turns,
                "chat_history": redact_secrets(
                    format_history(history, style="text"), secrets
                ),
                "last_assistant_reply": redact_secrets(last_assistant_reply, secrets),
                "initial_query": redact_secrets(
                    str(snapshot.get("initial_query") or snapshot.get("query") or ""),
                    secrets,
                ),
                "case_name": str(snapshot.get("name") or ""),
                "case_code": str(snapshot.get("code") or ""),
                "case_tags": "、".join(str(tag) for tag in case_tags) if case_tags else "",
            }
            prompt_text = render_prompt(ctx.simulator_prompt, variables, strict=False)
            chat = await chat_json(
                simulator,
                [
                    {
                        "role": "system",
                        "content": "你是用户模拟器，必须严格按用户给定的模板输出合法 JSON，不得输出 Markdown。",
                    },
                    {"role": "user", "content": prompt_text},
                ],
                json_mode=True,
                validator=_validate_simulator_payload,
            )
            return chat.data, prompt_text, chat.prompt_tokens, chat.completion_tokens

        async with LLMClient(ctx.simulator_model) as simulator:
            for turn_index in range(1, max_turns + 1):
                thought: str | None = None
                sim_status: str | None = None
                rendered_prompt: str | None = None
                sim_prompt_tokens = 0
                sim_completion_tokens = 0
                released_this_turn: list[dict[str, Any]] = []

                initial_query = (snapshot.get("initial_query") or "").strip()
                if turn_index == 1 and initial_query:
                    query = initial_query
                    input_source = "INITIAL"
                else:
                    await _publish_execution_event(
                        execution_id,
                        event_type="phase",
                        status="RUNNING",
                        phase=PHASE_SIMULATOR,
                        turn_index=turn_index,
                    )
                    data, rendered_prompt, p_tok, c_tok = await _ask_simulator(turn_index)
                    sim_prompt_tokens += p_tok
                    sim_completion_tokens += c_tok
                    # 模拟器 token 立即计入总额：下方 GOAL_ACHIEVED / GIVE_UP / 复读机
                    # 熔断等 break 路径会直接退出轮次循环，绕过循环尾部的累加。
                    simulator_tokens += p_tok + c_tok
                    if progress is not None:
                        progress.simulator_tokens = simulator_tokens
                    thought = str(data.get("thought") or "")
                    sim_status = str(data.get("status") or "CONTINUE").upper()
                    if sim_status == "GOAL_ACHIEVED":
                        termination = TerminationStatus.GOAL_ACHIEVED
                        notes.append(f"第 {turn_index} 轮模拟器判定目标已达成")
                        break
                    if sim_status == "GIVE_UP":
                        termination = TerminationStatus.GIVE_UP
                        notes.append(f"第 {turn_index} 轮模拟器放弃追问")
                        break
                    query = str(data.get("query") or "").strip()
                    if not query:
                        termination = TerminationStatus.GIVE_UP
                        notes.append(f"第 {turn_index} 轮模拟器返回空 query，视为放弃")
                        break
                    if previous_query is not None:
                        similarity = difflib.SequenceMatcher(
                            None, previous_query, query
                        ).ratio()
                        if similarity > settings.repetition_similarity_threshold:
                            termination = TerminationStatus.REPETITION_ABORT
                            notes.append(
                                f"第 {turn_index} 轮与上一轮提问相似度 {similarity:.2f} "
                                f"超过 {settings.repetition_similarity_threshold}，触发复读机熔断"
                            )
                            break
                    input_source = "SIMULATOR"
                    released_this_turn = self._detect_released(
                        query, hidden_items, released_keys
                    )
                    for item in released_this_turn:
                        released_keys.add(str(item["key"]))

                await _publish_execution_event(
                    execution_id,
                    event_type="phase",
                    status="RUNNING",
                    phase=PHASE_AGENT,
                    turn_index=turn_index,
                )
                response = await adapter.chat(
                    query,
                    session_id=session_id,
                    history=history,
                    extra_variables=_runtime_variables(
                        case_vars, execution_id, progress, turn_index
                    ),
                )
                session_id = session_updates_from_response(
                    session_mode, session_id, response.session_id
                )
                record, rule = await self._persist_turn_or_raise(
                    adapter=adapter,
                    execution_id=execution_id,
                    progress=progress,
                    turn_index=turn_index,
                    query=query,
                    input_source=input_source,
                    response=response,
                    session_id=session_id,
                    rules_enabled=rules_enabled,
                    expected_rules=snapshot.get("expected_rules"),
                    extra_fields={
                        "simulator_thought": thought,
                        "simulator_status": sim_status,
                        "hidden_context_released": released_this_turn or None,
                        "rendered_prompt": rendered_prompt,
                        "simulator_prompt_tokens": sim_prompt_tokens,
                        "simulator_completion_tokens": sim_completion_tokens,
                    },
                    turns_used_override=len(records) + 1,
                )
                records.append(record)
                if rule is not None:
                    rules.append(rule)
                history.append({"role": "user", "content": query})
                history.append({"role": "assistant", "content": response.final_answer})
                previous_query = query

                if terminate_keywords and any(
                    keyword and keyword in response.final_answer for keyword in terminate_keywords
                ):
                    termination = TerminationStatus.GOAL_ACHIEVED
                    notes.append(f"第 {turn_index} 轮命中提前终止关键词")
                    break

            # 修复边界差一：第 max_turns 轮拿到被测回复后，再请模拟器评估最后一轮是否已达成目标，
            # 避免在最后一轮恰好答对（或 max_turns=1）时被 100% 误判为 MAX_TURNS_EXCEEDED。
            if termination is None and records:
                await _publish_execution_event(
                    execution_id,
                    event_type="phase",
                    status="RUNNING",
                    phase=PHASE_SIMULATOR,
                    turn_index=max_turns,
                )
                data, _, p_tok, c_tok = await _ask_simulator(max_turns)
                simulator_tokens += p_tok + c_tok
                if progress is not None:
                    progress.simulator_tokens = simulator_tokens
                final_sim_status = str(data.get("status") or "CONTINUE").upper()
                if final_sim_status == "GOAL_ACHIEVED":
                    termination = TerminationStatus.GOAL_ACHIEVED
                    notes.append(f"第 {max_turns} 轮回复后模拟器判定目标已达成")
                elif final_sim_status == "GIVE_UP":
                    termination = TerminationStatus.GIVE_UP
                    notes.append(f"第 {max_turns} 轮回复后模拟器放弃追问")

        if termination is None:
            termination = TerminationStatus.MAX_TURNS_EXCEEDED
            notes.append(f"达到最大轮次 {max_turns} 仍未达成目标")

        merged = merge_rule_results(rules) if rules_enabled else None
        return ConversationResult(
            records=records,
            termination=termination,
            # 动态多轮的规则期望针对最终回复，这里以最后一轮校验结果作为硬校验结论
            rule_result=(rules[-1].to_dict() if rules else merged.to_dict()) if merged else None,
            simulator_tokens=simulator_tokens,
            notes=notes,
        )

    # ------------------------------------------------------------------ #
    # 混合裁决
    # ------------------------------------------------------------------ #
    @staticmethod
    def _mark_empty_answer_outcome(base: RunOutcome) -> RunOutcome:
        """兜底：所有轮次均无有效模型回答时跳过裁判，标为可重试环境异常。"""
        base.status = ExecutionStatus.ERROR
        base.pass_flag = False
        base.total_score = None
        base.error_kind = ERROR_KIND_ENV
        base.error_message = (
            "被测接口未返回有效模型结果（final_answer 为空），已跳过裁判并按环境异常重试"
        )
        return base

    async def _complete(
        self,
        ctx: ExecutionContext,
        snapshot: dict[str, Any],
        conversation: ConversationResult,
        wall_ms: float,
    ) -> RunOutcome:
        ttfts = [
            float(item["ttft_ms"])
            for item in conversation.records
            if item.get("ttft_ms") is not None
        ]
        avg_ttft = round(sum(ttfts) / len(ttfts), 2) if ttfts else None
        base = RunOutcome(
            status=ExecutionStatus.FAIL,
            pass_flag=False,
            total_score=0.0,
            termination_status=conversation.termination,
            turns_used=len(conversation.records),
            latency_ms=wall_ms,
            ttft_ms=avg_ttft,
            simulator_tokens=conversation.simulator_tokens,
            judge_tokens=0,
            rule_result=conversation.rule_result,
            judge_result=None,
            judges=[],
        )
        if conversation.notes:
            base.judge_result = {"notes": conversation.notes}

        grading_mode = str(snapshot.get("grading_mode") or "LEGACY")
        base.grading_mode = grading_mode
        if grading_mode == "ANSWER_CONTRACT":
            return await self._complete_contract(ctx, snapshot, conversation, base)

        if not conversation.records:
            base.error_message = "未产生任何有效对话轮次：" + "; ".join(conversation.notes)
            return base
        if not self._has_any_answer(conversation.records):
            return self._mark_empty_answer_outcome(base)

        case_type = str(snapshot.get("case_type") or "SINGLE")
        turn_grades: list[TurnGradeOutcome] = []
        if case_type == "STATIC_MULTI":
            aggregate, turn_grades, outcomes = await run_static_multi_turn_judges(
                models=ctx.judge_models,
                prompt_template=ctx.judge_prompt,
                snapshot=snapshot,
                turn_records=conversation.records,
                termination_status=conversation.termination,
                strategy=ctx.judge_strategy,
                threshold=ctx.pass_threshold,
                temperature=getattr(ctx, "judge_temperature", None),
                env_variables=getattr(getattr(ctx, "env", None), "variables", None),
                fail_fast_aborted=conversation.fail_fast_aborted,
            )
        else:
            variables = build_judge_variables(
                snapshot,
                conversation.records,
                conversation.termination,
                env_variables=getattr(getattr(ctx, "env", None), "variables", None),
            )
            aggregate, outcomes = await run_judges(
                models=ctx.judge_models,
                prompt_template=ctx.judge_prompt,
                variables=variables,
                strategy=ctx.judge_strategy,
                threshold=ctx.pass_threshold,
                termination_status=conversation.termination,
            )
        if conversation.notes:
            aggregate.setdefault("notes", []).extend(conversation.notes)
        aggregate.setdefault("policy_notes", [])
        if conversation.fail_fast_aborted and not any(
            "fail_fast" in str(note) for note in aggregate["policy_notes"]
        ):
            aggregate["policy_notes"].append(
                "因 fail_fast 提前中断，仅评判已执行轮次，整通判为不通过"
            )

        rule_passed = True
        if conversation.rule_result and conversation.rule_result.get("checks"):
            rule_passed = bool(conversation.rule_result.get("passed"))
        if not rule_passed:
            aggregate["policy_notes"].append("规则硬校验未通过，最终判定为不通过")
            session_failed = any(
                isinstance(check, dict)
                and str(check.get("label") or "").startswith("会话级 · ")
                and check.get("passed") is False
                for check in (conversation.rule_result or {}).get("checks") or []
            )
            if session_failed:
                aggregate["policy_notes"].append(
                    "会话级规则硬校验未通过，最终判定为不通过"
                )

        from agent_eval.services.grading.multi_turn_online import evaluate_online_multi_turn

        online_mt = evaluate_online_multi_turn(snapshot, conversation.records)
        if online_mt.has_checks:
            aggregate["multi_turn_online"] = online_mt.to_summary_dict()
            for note in online_mt.policy_notes:
                if note not in aggregate["policy_notes"]:
                    aggregate["policy_notes"].append(note)

        passed = (
            bool(aggregate.get("pass"))
            and rule_passed
            and online_mt.gate_passed
            and not conversation.fail_fast_aborted
        )
        if conversation.termination in {
            TerminationStatus.MAX_TURNS_EXCEEDED,
            TerminationStatus.REPETITION_ABORT,
        }:
            passed = False
        if conversation.termination == TerminationStatus.MAX_TURNS_EXCEEDED:
            status = ExecutionStatus.MAX_TURNS_EXCEEDED
        elif conversation.termination == TerminationStatus.REPETITION_ABORT:
            status = ExecutionStatus.REPETITION_ABORT
        else:
            status = ExecutionStatus.PASS if passed else ExecutionStatus.FAIL

        # 最终判定同步回写聚合结果，避免 pass_flag 与 judge_result.pass 矛盾，
        # 并保证 LEGACY 追问自检能按聚合结论正确触发。
        aggregate["pass"] = passed

        first_err_candidates = [
            t
            for t in (
                online_mt.first_error_turn,
                aggregate.get("first_error_turn"),
                *(g.turn_index for g in turn_grades if g.pass_flag is False),
            )
            if isinstance(t, int) and t >= 1
        ]
        first_error_turn = min(first_err_candidates) if first_err_candidates else None
        if not passed and first_error_turn is not None:
            aggregate["first_error_turn"] = first_error_turn

        base.status = status
        base.pass_flag = passed
        raw_total = aggregate.get("total_score")
        base.total_score = float(raw_total) if raw_total is not None else None
        base.judge_tokens = int(aggregate.get("judge_tokens") or 0)
        base.judge_result = aggregate
        base.judges = outcomes
        base.turn_grades = turn_grades
        base.turn_checkpoints = online_mt.turn_results
        base.first_error_turn = first_error_turn if not passed else None
        if aggregate.get("incomplete_fatal"):
            # P1-08：成功裁判数不足有效多数，裁决不完整 → 可重试 ERROR，而非静默记 PASS/FAIL
            base.status = ExecutionStatus.ERROR
            base.pass_flag = False
            aggregate["pass"] = False
            base.error_kind = ERROR_KIND_JUDGE_UNAVAILABLE
            if aggregate.get("scoring_scope") == "PER_TURN":
                successful_turns = int(aggregate.get("successful_turn_count") or 0)
                turn_count = int(aggregate.get("turn_count") or 0)
                failed_turns = aggregate.get("failed_turns") or []
                failed_text = (
                    "、".join(f"T{int(index)}" for index in failed_turns) or "无"
                )
                base.error_message = (
                    f"逐轮裁判不完整（成功轮次 {successful_turns} / 总轮次 {turn_count}，"
                    f"失败轮次 {failed_text}），裁决结果不可信: "
                    + "; ".join(aggregate.get("errors") or [])[:1500]
                )
            else:
                base.error_message = (
                    "裁判调用不完整（成功 "
                    f"{aggregate.get('judge_count')} / 配置 {len(ctx.judge_models)}），"
                    "裁决结果不可信: " + "; ".join(aggregate.get("errors") or [])[:1500]
                )
        if conversation.termination in {
            TerminationStatus.GOAL_ACHIEVED,
            TerminationStatus.GIVE_UP,
        }:
            base.termination_status = conversation.termination
        return base

    async def _complete_contract(
        self,
        ctx: ExecutionContext,
        snapshot: dict[str, Any],
        conversation: ConversationResult,
        base: RunOutcome,
    ) -> RunOutcome:
        """答案契约判分：正确性只看最终答案，四维裁判降级为质量分。"""
        from agent_eval.services.grading import grade_answer

        # 契约模式与规则硬校验互斥：不落库、不展示规则校验结果。
        base.rule_result = None

        if not conversation.records:
            base.error_message = "未产生任何有效对话轮次：" + "; ".join(conversation.notes)
            base.answer_grading = {
                "passed": False,
                "gates": {"safety": False, "behavior": False, "facts": False, "extras": False},
                "pass_threshold": ctx.pass_threshold,
                "notes": conversation.notes,
            }
            return base
        if not self._has_any_answer(conversation.records):
            return self._mark_empty_answer_outcome(base)

        grading = await grade_answer(
            snapshot=snapshot,
            turn_records=conversation.records,
            judge_model=ctx.judge_models[0] if ctx.judge_models else None,
            pass_threshold=ctx.pass_threshold,
        )

        quality: dict[str, Any] | None = None
        outcomes: list[JudgeOutcome] = []
        turn_grades: list[TurnGradeOutcome] = []
        try:
            case_type = str(snapshot.get("case_type") or "SINGLE")
            if case_type == "STATIC_MULTI":
                quality, turn_grades, outcomes = await run_static_multi_turn_judges(
                    models=ctx.judge_models,
                    prompt_template=ctx.judge_prompt,
                    snapshot=snapshot,
                    turn_records=conversation.records,
                    termination_status=conversation.termination,
                    strategy=ctx.judge_strategy,
                    threshold=ctx.pass_threshold,
                    temperature=getattr(ctx, "judge_temperature", None),
                    env_variables=getattr(
                        getattr(ctx, "env", None), "variables", None
                    ),
                    advisory_only=True,
                )
            else:
                variables = build_judge_variables(
                    snapshot,
                    conversation.records,
                    conversation.termination,
                    env_variables=getattr(
                        getattr(ctx, "env", None), "variables", None
                    ),
                )
                quality, outcomes = await run_judges(
                    models=ctx.judge_models,
                    prompt_template=ctx.judge_prompt,
                    variables=variables,
                    strategy=ctx.judge_strategy,
                    threshold=ctx.pass_threshold,
                    termination_status=conversation.termination,
                )
        except Exception as exc:
            logger.warning("契约模式质量分裁判不可用: %s", exc)
            quality = {
                "error": f"{type(exc).__name__}: {exc}",
                "notes": ["质量分裁判不可用，已跳过（不影响正确性）"],
            }
            turn_grades = []
            outcomes = []

        from agent_eval.services.grading.multi_turn_online import evaluate_online_multi_turn

        online_mt = evaluate_online_multi_turn(snapshot, conversation.records)
        passed = grading.passed and online_mt.gate_passed
        if conversation.termination in {
            TerminationStatus.MAX_TURNS_EXCEEDED,
            TerminationStatus.REPETITION_ABORT,
        }:
            passed = False
        if conversation.termination == TerminationStatus.MAX_TURNS_EXCEEDED:
            status = ExecutionStatus.MAX_TURNS_EXCEEDED
        elif conversation.termination == TerminationStatus.REPETITION_ABORT:
            status = ExecutionStatus.REPETITION_ABORT
        else:
            status = ExecutionStatus.PASS if passed else ExecutionStatus.FAIL

        notes = list(grading.notes) + list(conversation.notes) + list(online_mt.policy_notes)
        first_err_candidates = [
            t
            for t in (
                online_mt.first_error_turn,
                (quality or {}).get("first_error_turn") if isinstance(quality, dict) else None,
            )
            if isinstance(t, int) and t >= 1
        ]
        first_error_turn = min(first_err_candidates) if first_err_candidates else None
        if not passed and first_error_turn is None and conversation.records:
            first_error_turn = len(conversation.records)

        base.status = status
        base.pass_flag = passed
        base.total_score = grading.total_score
        base.answer_grading = grading.to_dict()
        # 熔断覆盖 passed=False 时同步回写 answer_grading 与 judge_result，保证追问自检准确触发
        base.answer_grading["passed"] = passed
        base.answer_grading["pass_threshold"] = ctx.pass_threshold
        if online_mt.has_checks:
            base.answer_grading["multi_turn_online"] = online_mt.to_summary_dict()
        if grading.unverified:
            # P0-05：全部 Must 事实无法验证 → 可重试 ERROR，绝不落 PASS
            base.status = ExecutionStatus.ERROR
            base.pass_flag = False
            base.error_kind = grading.unverified_reason or ERROR_KIND_GRADING_UNVERIFIED
            base.error_message = (
                "全部 Must 事实无法验证，判分结果不可信（"
                f"{base.error_kind}）："
                + "; ".join(item for item in grading.notes if "未验证" in item)[:1500]
            )
            base.answer_grading["passed"] = False
        base.fact_results = grading.fact_dicts()
        base.diagnostics = grading.diagnostics
        base.lucky_pass = grading.lucky_pass
        base.root_cause = grading.root_cause
        base.grader_version = grading.grader_version
        base.as_of = str(snapshot.get("as_of") or "") or None
        base.judge_tokens = int((quality or {}).get("judge_tokens") or 0) + int(
            grading.judge_tokens or 0
        )
        base.judges = outcomes
        base.turn_grades = turn_grades
        base.turn_checkpoints = online_mt.turn_results
        base.first_error_turn = first_error_turn if not passed else None
        base.judge_result = {
            "mode": "ANSWER_CONTRACT",
            "passed": passed,
            "gates": grading.gates,
            "scorecard": grading.scorecard,
            "root_cause": grading.root_cause,
            "lucky_pass": grading.lucky_pass,
            "grader_version": grading.grader_version,
            "threshold": ctx.pass_threshold,
            "notes": notes,
            # 四维裁判仅作质量分参考，不参与 pass
            "quality": quality,
            "unverified": grading.unverified,
            "unverified_reason": grading.unverified_reason,
        }
        if online_mt.has_checks:
            base.judge_result["multi_turn_online"] = online_mt.to_summary_dict()
        if isinstance(quality, dict) and quality.get("aspect_results"):
            base.judge_result["aspect_results"] = quality["aspect_results"]
        if not passed and first_error_turn is not None:
            base.judge_result["first_error_turn"] = first_error_turn
        if grading.unverified:
            base.judge_result["passed"] = False
        if conversation.termination in {
            TerminationStatus.GOAL_ACHIEVED,
            TerminationStatus.GIVE_UP,
        }:
            base.termination_status = conversation.termination
        return base

    # ------------------------------------------------------------------ #
    # 持久化
    # ------------------------------------------------------------------ #
    async def _create_execution(
        self,
        *,
        case_id: int,
        case_version: int,
        snapshot: dict[str, Any],
        task_id: int | None,
        source: str,
        environment_id: int | None,
        attempt_no: int,
    ) -> tuple[int, str | None]:
        trace_ref: str | None = None
        async with trace_store.write_permit(), SessionLocal() as db:
            record = ExecutionRecord(
                trace_uid=str(uuid.uuid7()),
                task_id=task_id,
                case_id=case_id,
                case_version=case_version,
                # 新执行默认不再把整份快照写进 PG；落盘失败时回退内联。
                case_snapshot=None,
                environment_id=environment_id or snapshot.get("environment_id"),
                source=source,
                status="RUNNING",
                grading_mode=str(snapshot.get("grading_mode") or "LEGACY"),
                attempt_no=max(1, int(attempt_no)),
                project_stage=current_project_stage_var.get(),
                started_at=now(),
            )
            # 冻结本执行生效的最大轮次（与 _run_dynamic 使用同一钳制口径）
            max_turns_raw = snapshot.get("max_turns")
            if max_turns_raw:
                try:
                    record.max_turns = max(
                        1, min(int(max_turns_raw), settings.max_turns_hard_limit)
                    )
                except (TypeError, ValueError):
                    record.max_turns = None
            db.add(record)
            # 先 flush 拿到主键，再按执行号写轨迹文件。
            await db.flush()
            project_id = current_project_id()
            if project_id is None:
                if not settings.trace_inline_fallback:
                    raise TraceStorageError("缺少项目上下文，无法写入 Trace 冷数据")
                record.case_snapshot = snapshot
            else:
                try:
                    ref = await trace_store.save_execution_trace(
                        project_id=int(project_id),
                        execution_id=int(record.id),
                        task_id=task_id,
                        payload={
                            "case_snapshot": snapshot,
                            "case_version": int(case_version),
                            "source": str(source),
                            "created_at": now().isoformat(timespec="seconds"),
                        },
                        merge=False,
                        domain_code=current_domain_code_var.get(),
                        stage=current_project_stage_var.get(),
                    )
                    trace_ref = ref.ref
                    record.trace_blob_ref = ref.ref
                    record.case_snapshot = None
                except TraceStorageError:
                    if not settings.trace_inline_fallback:
                        raise
                    logger.warning(
                        "Trace 落盘不可用，回退 PG 内联 execution=%s", record.id
                    )
                    record.case_snapshot = snapshot
            await db.commit()
            # 主键在 INSERT 时已回填，无需 refresh——那会额外触发一次整行
            # SELECT 外加 turns/judges 的 selectin 空查询往返。
            return int(record.id), trace_ref

    async def _adopt_execution(
        self,
        *,
        execution_id: int,
        case_version: int,
        snapshot: dict[str, Any],
        task_id: int | None,
        source: str,
        environment_id: int | None,
        attempt_no: int,
        claimed_worker_id: str | None = None,
        expected_reclaim_count: int | None = None,
        progress: _RunProgress | None = None,
    ) -> str | None:
        """接管 Worker 已抢占的 QUEUED 占位行（Phase 3）。

        不新建执行记录：复用队列行主键，把它推进为 RUNNING 并写入
        冻结快照/轨迹文件，确保一条用例只有一个执行号、批次计数不重复。

        队列模式下以行锁复核围栏：占位行必须仍由 ``claimed_worker_id`` 持有，
        否则说明已被回收重排或被其他 Worker 接管，立即放弃本次执行。
        ``expected_reclaim_count``（claim_batch 时透传）在行锁内强制比对，
        消除抢占到接管之间极短窗口的代际错位（ARCH-005 Fix-1）。

        当 ``reclaim_count > 0``（本次为故障接管）时，同事务原子清空旧 Worker
        遗留的 TurnTrace / JudgeResult / FactResult 与执行汇总列，并重置冷盘
        ``.json.zst`` / ``.journal.json.zst``，避免旧尾部轮次永久残留。

        AUDIT-006：按「锁外预检 → 锁外写冷盘 → 短事务持锁复核并落库」三段执行，
        占位行锁内不再执行重置 / 压缩写盘等阻塞 I/O；预检与落库之间围栏若已
        变化，持锁复核会再次失配，由调用方按 ``LeaseLostError`` 丢弃本次执行。
        """
        async with trace_store.write_permit():
            # ---- 锁外预检：围栏 / 状态校验不持行锁 ----
            async with SessionLocal() as db:
                record = await self._lock_fenced_record(
                    db, execution_id, None, for_update=False
                )
                if record is None:
                    raise ValidationError(f"待执行记录不存在: {execution_id}")
                actual_reclaim_count = int(record.reclaim_count or 0)
                if (
                    expected_reclaim_count is not None
                    and actual_reclaim_count != int(expected_reclaim_count)
                ):
                    raise LeaseLostError(
                        f"执行记录 {execution_id} 租约代际已变化: "
                        f"expected={expected_reclaim_count} actual={actual_reclaim_count}"
                    )
                if claimed_worker_id is not None and str(
                    record.claimed_by_worker_id or ""
                ) != claimed_worker_id:
                    raise LeaseLostError(
                        f"执行记录 {execution_id} 已不由 Worker {claimed_worker_id} 持有"
                    )
                if str(record.status) not in {
                    ExecutionStatus.QUEUED.value,
                    ExecutionStatus.RUNNING.value,
                }:
                    raise ValidationError(
                        f"执行记录状态不可执行: {execution_id} status={record.status}"
                    )
                old_trace_ref = record.trace_blob_ref
                record_id = int(record.id)
            if claimed_worker_id is not None and progress is not None:
                progress.fence = _ExecutionFence(
                    worker_id=claimed_worker_id,
                    reclaim_count=actual_reclaim_count,
                )
            if progress is not None:
                progress.reclaim_count = actual_reclaim_count
            # ---- 锁外写冷盘：接管清场重置 + 冻结快照落盘 ----
            trace_ref: str | None = old_trace_ref
            inline_snapshot: dict[str, Any] | None = None
            project_id = current_project_id()
            if project_id is None:
                if not settings.trace_inline_fallback:
                    raise TraceStorageError("缺少项目上下文，无法写入 Trace 冷数据")
                inline_snapshot = snapshot
            else:
                if actual_reclaim_count > 0:
                    # 接管清场：旧轨迹与新租约的轮次互不相干，先重置冷盘文件。
                    try:
                        await trace_store.reset_execution_trace(
                            project_id=int(project_id),
                            execution_id=record_id,
                            task_id=task_id,
                            trace_ref=old_trace_ref,
                            domain_code=current_domain_code_var.get(),
                            stage=current_project_stage_var.get(),
                        )
                    except TraceStorageError:
                        if not settings.trace_inline_fallback:
                            raise
                        logger.warning(
                            "接管清场重置冷盘 Trace 失败，继续使用新轨迹 execution=%s",
                            record_id,
                            exc_info=True,
                        )
                try:
                    ref = await trace_store.save_execution_trace(
                        project_id=int(project_id),
                        execution_id=record_id,
                        task_id=task_id,
                        payload={
                            "case_snapshot": snapshot,
                            "case_version": int(case_version),
                            "source": str(source),
                            "created_at": now().isoformat(timespec="seconds"),
                        },
                        merge=False,
                        domain_code=current_domain_code_var.get(),
                        stage=current_project_stage_var.get(),
                    )
                    trace_ref = ref.ref
                except TraceStorageError:
                    if not settings.trace_inline_fallback:
                        raise
                    logger.warning(
                        "Trace 落盘不可用，回退 PG 内联 execution=%s", record_id
                    )
                    inline_snapshot = snapshot
                    if actual_reclaim_count > 0:
                        trace_ref = None
            # ---- 短事务：持锁复核围栏并落库，提交即释放占位行锁 ----
            async with SessionLocal() as db:
                record = await self._lock_fenced_record(
                    db, execution_id, progress.fence if progress is not None else None
                )
                if (
                    record is None
                    or (
                        expected_reclaim_count is not None
                        and int(record.reclaim_count or 0) != int(expected_reclaim_count)
                    )
                    or str(record.status)
                    not in {ExecutionStatus.QUEUED.value, ExecutionStatus.RUNNING.value}
                ):
                    await db.rollback()
                    logger.warning(
                        "STALE_RESULT_DISCARDED execution=%s reason=adopt_fence_mismatch",
                        execution_id,
                    )
                    raise LeaseLostError(f"执行记录 {execution_id} 租约已易主，放弃接管")
                if actual_reclaim_count > 0:
                    # 接管清场：与刷新占位行同一事务，避免新 Worker 提前结束留下旧轮次。
                    await db.execute(
                        delete(TurnTrace).where(TurnTrace.execution_id == execution_id)
                    )
                    await db.execute(
                        delete(JudgeResult).where(JudgeResult.execution_id == execution_id)
                    )
                    await db.execute(
                        delete(FactResult).where(FactResult.execution_id == execution_id)
                    )
                    record.turns_used = 0
                    record.total_score = None
                    record.pass_flag = None
                    record.termination_status = None
                    record.rule_result = None
                    record.judge_result = None
                    record.answer_grading = None
                    record.fact_results = None
                    record.self_check = None
                    record.diagnostics = None
                    # ARCH-006：故障接管重跑必须作废旧异步回填调度
                    record.telemetry_status = "NONE"
                    record.telemetry_attempts = 0
                    record.telemetry_next_retry_at = None
                record.status = ExecutionStatus.RUNNING.value
                record.started_at = now()
                record.finished_at = None
                record.error_kind = None
                record.error_message = None
                record.source = source
                record.task_id = task_id
                record.case_version = int(case_version)
                record.attempt_no = max(1, int(attempt_no))
                record.environment_id = environment_id or snapshot.get("environment_id")
                record.grading_mode = str(snapshot.get("grading_mode") or "LEGACY")
                max_turns_raw = snapshot.get("max_turns")
                if max_turns_raw:
                    try:
                        record.max_turns = max(
                            1, min(int(max_turns_raw), settings.max_turns_hard_limit)
                        )
                    except (TypeError, ValueError):
                        record.max_turns = None
                record.trace_blob_ref = trace_ref
                record.case_snapshot = inline_snapshot
                await db.commit()
            return trace_ref

    async def _bind_environment(
        self,
        execution_id: int,
        environment_id: int | None,
        *,
        fence: _ExecutionFence | None = None,
    ) -> None:
        if environment_id is None:
            return
        # m-01：队列模式复用 (claimed_by_worker_id, reclaim_count) 围栏，
        # 已被回收重排的旧 Worker 不得把环境写回新租约的执行行。
        conditions = [ExecutionRecord.id == execution_id]
        if fence is not None:
            conditions.extend(
                [
                    ExecutionRecord.status == ExecutionStatus.RUNNING.value,
                    ExecutionRecord.claimed_by_worker_id == fence.worker_id,
                    ExecutionRecord.reclaim_count == fence.reclaim_count,
                ]
            )
        async with SessionLocal() as db:
            await db.execute(
                update(ExecutionRecord)
                .where(*conditions)
                .values(environment_id=environment_id)
            )
            await db.commit()

    @staticmethod
    async def _lock_fenced_record(
        db: AsyncSession,
        execution_id: int,
        fence: _ExecutionFence | None,
        *,
        for_update: bool = True,
    ) -> ExecutionRecord | None:
        """行锁内读取执行记录并校验围栏；失配返回 None，调用方必须丢弃本次写入。

        ``for_update=False`` 为 AUDIT-006 新增的锁外轻量预检：不持 ``FOR UPDATE``，
        仅用于在写冷盘前提前发现围栏失效，真正的围栏复核仍以持锁读取为准。
        """
        stmt = (
            select(ExecutionRecord)
            .where(ExecutionRecord.id == execution_id)
            .options(noload("*"))
        )
        if for_update:
            stmt = stmt.with_for_update()
        record = await db.scalar(stmt)
        if record is None or not _fence_holds(record, fence):
            return None
        return record

    @staticmethod
    async def _task_abort_intended(task_id: int | None) -> bool:
        """队列模式下任务已带终止意图：即使执行行尚未被收口也不得再写入结果。"""
        if task_id is None:
            return False
        try:
            state = await control_store.get_state(task_id)
        except Exception:
            return False
        return state in {ControlState.ABORTING.value, ControlState.ABORTED.value}

    @staticmethod
    async def _task_abort_intended_db(db: AsyncSession, task_id: int | None) -> bool:
        """同事务内按 ``batch_task`` 行复核终止意图（AUDIT-006）。

        锁内复核改读 DB 而非 Redis：``abort`` 落库时会把 ``control_state`` 置为
        ABORTING，与 Redis 控制位同义；按主键读取不触发行锁等待，也避免在持有
        执行行锁期间进行可能挂起 5s 的 Redis 往返。
        """
        if task_id is None:
            return False
        row = await db.execute(
            select(BatchTask.status, BatchTask.control_state).where(
                BatchTask.id == int(task_id)
            )
        )
        status, control = row.one_or_none() or (None, None)
        return str(status or "") != TaskStatus.RUNNING.value or str(control or "") in {
            ControlState.ABORTING.value,
            ControlState.ABORTED.value,
        }

    async def _precheck_fence(
        self,
        execution_id: int,
        *,
        fence: _ExecutionFence | None,
        task_id: int | None,
        active_only: bool = False,
    ) -> tuple[bool, str]:
        """AUDIT-006：写冷盘前的锁外轻量围栏预检（不持行锁、不做磁盘 I/O）。

        返回 ``(ok, reason)``；``reason`` 为 ``fence_mismatch`` / ``terminal_status``
        / ``task_aborted`` 之一，供调用方打点。预检通过不代表围栏仍然有效，
        持锁事务内必须再次复核。
        """
        try:
            async with SessionLocal() as db:
                record = await self._lock_fenced_record(db, execution_id, fence, for_update=False)
                if record is None:
                    return False, "fence_mismatch"
                if active_only and str(record.status) not in ACTIVE_EXEC_STATUSES:
                    return False, "terminal_status"
                if fence is not None and (
                    await self._task_abort_intended(task_id)
                    or await self._task_abort_intended_db(db, task_id)
                ):
                    return False, "task_aborted"
        except LeaseLostError:
            raise
        except Exception:
            # 预检只是优化路径：读库失败不影响后续持锁复核的权威判定。
            logger.debug("围栏预检读取失败 execution=%s", execution_id, exc_info=True)
        return True, ""

    async def _save_turn(
        self,
        execution_id: int,
        data: dict[str, Any],
        *,
        progress: _RunProgress | None = None,
    ) -> None:
        heavy_payload = {
            field: data.get(field) for field in HEAVY_TRACE_FIELDS
        }
        # final_answer 在 PG 只保留前 1000 字检索摘要，完整文本随 .json.zst 落盘。
        # 落盘前统一用当前环境密钥做脱敏，避免 PG 摘要/错误堆栈泄露明文密钥。
        secrets = current_secret_values_var.get()
        heavy_payload = {
            field: redact_secrets(value, secrets)
            for field, value in heavy_payload.items()
        }
        full_final_answer = redact_secrets(data.get("final_answer"), secrets)
        heavy_payload["final_answer"] = full_final_answer
        light_data = {
            key: redact_secrets(value, secrets)
            for key, value in data.items()
            if key not in HEAVY_TRACE_FIELDS
        }
        if isinstance(light_data.get("final_answer"), str):
            light_data["final_answer"] = light_data["final_answer"][:1000]
        turn_index = int(data.get("turn_index") or 0)
        fence = progress.fence if progress is not None else None
        task_id = progress.task_id if progress is not None else None
        trace_ref = progress.trace_ref if progress is not None else None
        project_id = current_project_id()
        # ARCH-008：先拿写盘许可再进入 DB 事务，排队协程零占用 DB 连接/行锁。
        # AUDIT-006：压缩写盘在行锁外完成——① 锁外轻量预检围栏，② 受 write_permit()
        # 限流写冷盘，③ 短事务 SELECT ... FOR UPDATE 复核围栏并只落 DB 元数据。
        # 围栏在 ③ 失配时回滚刚写出的孤儿轮次文件，租约易主期间绝不留下脏轨迹。
        async with trace_store.write_permit():
            ok, reason = await self._precheck_fence(
                execution_id, fence=fence, task_id=task_id
            )
            if not ok:
                self._log_stale_turn(execution_id, turn_index, reason)
                raise LeaseLostError(
                    f"执行记录 {execution_id} 租约已易主，丢弃第 {turn_index} 轮"
                    if reason == "fence_mismatch"
                    else f"任务已终止，丢弃执行 {execution_id} 的第 {turn_index} 轮"
                )
            stored = False
            payload_size: int | None = None
            marks: TraceFileStore.TurnFileMarks | None = None
            written: TraceFileRef | None = None
            if project_id is not None:
                try:
                    if trace_ref:
                        marks = await trace_store.turn_file_marks(
                            project_id=int(project_id),
                            execution_id=int(execution_id),
                            trace_ref=trace_ref,
                            domain_code=current_domain_code_var.get(),
                            stage=current_project_stage_var.get(),
                        )
                    ref = await trace_store.write_turn_payload(
                        project_id=int(project_id),
                        execution_id=int(execution_id),
                        task_id=task_id,
                        turn_index=turn_index,
                        payload=heavy_payload,
                        trace_ref=trace_ref,
                        domain_code=current_domain_code_var.get(),
                        stage=current_project_stage_var.get(),
                    )
                    trace_ref = ref.ref
                    payload_size = ref.size_bytes
                    written = ref
                    stored = True
                    if progress is not None:
                        progress.trace_ref = ref.ref
                except TraceStorageError:
                    if not settings.trace_inline_fallback:
                        raise
                    logger.warning(
                        "Trace 轮次落盘不可用，回退 PG 内联 execution=%s turn=%s",
                        execution_id,
                        turn_index,
                    )
            elif not settings.trace_inline_fallback:
                raise TraceStorageError("缺少项目上下文，无法写入 Trace 轮次")

            if not stored:
                # 回退：重型字段仍写 PG，保持旧读路径可用。
                light_data.update(heavy_payload)
            # 短事务：持锁复核围栏后只写 DB 元数据，提交即释放行锁。
            async with SessionLocal() as db:
                record = await self._lock_fenced_record(db, execution_id, fence)
                stale_reason = ""
                if record is None:
                    stale_reason = "fence_mismatch"
                elif fence is not None and await self._task_abort_intended_db(
                    db, task_id
                ):
                    # AUDIT-061：持有执行行锁期间只读 DB control_state，
                    # 绝不再做可能挂起 5s 的 Redis 往返（Redis 复核已在锁外预检完成）。
                    stale_reason = "task_aborted"
                if stale_reason:
                    await db.rollback()
                    self._log_stale_turn(execution_id, turn_index, stale_reason)
                    if stored and trace_ref and project_id is not None:
                        # 围栏失效：清理刚写出的孤儿轮次，避免污染新租约持有方的轨迹。
                        await trace_store.discard_turn_payload(
                            project_id=int(project_id),
                            execution_id=int(execution_id),
                            trace_ref=trace_ref,
                            marks=marks or TraceFileStore.TurnFileMarks(None, None),
                            written=written,
                            domain_code=current_domain_code_var.get(),
                            stage=current_project_stage_var.get(),
                        )
                        if progress is not None:
                            progress.trace_ref = None
                    raise LeaseLostError(
                        f"执行记录 {execution_id} 租约已易主，丢弃第 {turn_index} 轮"
                        if stale_reason == "fence_mismatch"
                        else f"任务已终止，丢弃执行 {execution_id} 的第 {turn_index} 轮"
                    )
                # 幂等替换：同一执行的同一轮次只保留一行，杜绝旧尝试残留重复写入。
                await db.execute(
                    delete(TurnTrace).where(
                        TurnTrace.execution_id == execution_id,
                        TurnTrace.turn_index == turn_index,
                    )
                )
                row = TurnTrace(execution_id=execution_id, **light_data)
                if stored and trace_ref:
                    row.trace_blob_ref = trace_ref
                    row.payload_size_bytes = payload_size
                db.add(row)
                await db.commit()
        try:
            event_data = {
                field: getattr(row, field)
                for field in TurnTraceOut.model_fields
                if hasattr(row, field)
            }
            event_data.update(heavy_payload)
            turn_payload: TurnTraceOut | None = TurnTraceOut.model_validate(event_data)
        except Exception:
            # 事件序列化失败不能影响用例落库；前端收到无载荷的 turn
            # 事件时会自动回退到一次详情对账。
            logger.debug("轮次事件序列化失败 execution=%s", execution_id, exc_info=True)
            turn_payload = None
        await _publish_execution_event(
            execution_id,
            event_type="turn",
            status="RUNNING",
            turn_index=turn_index,
            turns_used=turn_index,
            turn=turn_payload,
        )

    @staticmethod
    def _log_stale_turn(execution_id: int, turn_index: int, reason: str) -> None:
        logger.warning(
            "STALE_RESULT_DISCARDED turn=%s execution=%s reason=%s",
            turn_index,
            execution_id,
            reason,
        )

    @staticmethod
    def _log_stale_finalize(execution_id: int, status: str, reason: str) -> None:
        logger.warning(
            "STALE_RESULT_DISCARDED execution=%s status=%s reason=%s",
            execution_id,
            status,
            reason,
        )

    async def _run_telemetry_sync(
        self,
        *,
        adapter: TargetApiAdapter,
        ctx: ExecutionContext,
        snapshot: dict[str, Any],
        conversation: ConversationResult,
        outcome: RunOutcome,
        execution_id: int,
        progress: _RunProgress | None,
    ) -> None:
        """阶段 A：主对话/判分完成后的低超时同步轨道采集（绝不阻断判分 SLA）。"""
        provider_id = getattr(ctx.env, "telemetry_provider_id", None)
        if not provider_id:
            return
        binding = dict(getattr(ctx.env, "telemetry_binding", None) or {})
        provider_row: TelemetryProvider | None = None
        execution_row: ExecutionRecord | None = None
        try:
            async with SessionLocal() as db:
                provider_row = await db.get(TelemetryProvider, int(provider_id))
                # P2-4：阶段 A 上下文使用执行记录的真实时间窗与 trace_uid（而非临时 now()/""）。
                execution_row = await db.get(ExecutionRecord, int(execution_id))
                if provider_row is None or not bool(provider_row.is_active):
                    return
        except Exception:
            logger.warning("同步遥测底座读取失败 execution=%s", execution_id, exc_info=True)
            return
        delays = [
            float(item)
            for item in (provider_row.async_retry_delays or [5, 15, 45, 120])
            if float(item) > 0
        ] or [5.0]
        # P2-01：GENERIC_HTTP 未开启 async_detail_pipeline 时默认不做无谓异步调度
        default_async = (
            bool(
                ((provider_row.collector_config or {}).get("async_detail_pipeline") or {}).get(
                    "enabled", False
                )
            )
            if str(provider_row.provider_type).upper() == "GENERIC_HTTP"
            else True
        )
        async_enabled = bool(binding.get("async_enabled", default_async))
        sync_enabled = bool(binding.get("sync_enabled", True))
        project_id = current_project_id()
        trace_ref = progress.trace_ref if progress is not None else None
        # P2-02：无冷盘 trace_ref（如 trace_inline_fallback）不标记 ENRICHED/PARTIAL
        if project_id is None or not trace_ref:
            logger.warning(
                "执行无冷盘 trace_ref，跳过遥测轨道回填 execution=%s", execution_id
            )
            return
        if not sync_enabled:
            if async_enabled:
                outcome.telemetry_status = "PENDING"
                outcome.telemetry_next_retry_at = now() + timedelta(seconds=delays[0])
            return
        if not conversation.records:
            return
        session_id = None
        for record in reversed(conversation.records):
            if record.get("session_id"):
                session_id = str(record["session_id"])
                break
        timeout = float(provider_row.sync_timeout_seconds or 3.0)
        # P2-4：真实执行元数据；finished_at 在执行尚未收口时取当前时间点作为阶段 A 结束时刻。
        real_started_at = (
            execution_row.started_at
            if execution_row is not None and execution_row.started_at is not None
            else now()
        )
        real_finished_at = (
            execution_row.finished_at
            if execution_row is not None and execution_row.finished_at is not None
            else now()
        )
        real_trace_uid = (
            str(execution_row.trace_uid)
            if execution_row is not None and execution_row.trace_uid
            else ""
        )

        def _context(client: Any) -> Any:
            return telemetry_runner.build_context(
                execution_id=execution_id,
                trace_uid=real_trace_uid,
                project_id=int(project_id or 0),
                session_id=session_id,
                started_at=real_started_at,
                finished_at=real_finished_at,
                hook_variables=adapter.hook_variables,
                request_variables=snapshot.get("request_variables") or {},
                binding_config=binding,
                provider_config=provider_row.collector_config or {},
                turns=list(conversation.records),
                http_client=client,
            )

        # P3：阶段 A 与阶段 B 对齐，底座自身 auth_config / collector_config 凭据
        # 也要进入本段脱敏集合；finally 复位，避免污染后续收口逻辑。
        provider_secret_token = self._merge_provider_secrets(provider_row)
        holder = build_holder(
            f"telemetry:{settings.worker_id or 'executor'}",
            execution_id,
            int(progress.reclaim_count or 0) if progress is not None else 0,
        )
        # 开启异步回填时绝不阻断主判分 SLA；仅同步（无异步管线）底座允许极短等待。
        wait_seconds = 0.0 if async_enabled else min(1.0, max(0.0, timeout * 0.5))

        async def _collect_with_slot() -> Any | None:
            async with provider_slot(
                int(provider_id),
                max(1, int(getattr(provider_row, "max_concurrency", 20) or 20)),
                holder,
                timeout_seconds=timeout,
                wait_seconds=wait_seconds,
            ) as acquired:
                if not acquired:
                    return None
                async with asyncio.timeout(timeout + 1.0):
                    return await telemetry_runner.collect_session_sync(
                        provider_row, _context, timeout_seconds=timeout
                    )

        try:
            try:
                result = await _collect_with_slot()
            except TimeoutError:
                logger.info("同步遥测阶段超时已降级 execution=%s", execution_id)
                outcome.telemetry_status = "PENDING"
                outcome.telemetry_next_retry_at = now() + timedelta(
                    seconds=delays[0] + random.uniform(0.0, 2.0)
                )
                payload: dict[str, Any] = {
                    "last_error": "阶段 A 同步采集超时，已降级为异步回填",
                    "provider_id": provider_id,
                }
                if not async_enabled:
                    payload["pending_sync_fallback"] = True
                await self._save_telemetry_root(
                    execution_id=execution_id,
                    project_id=project_id,
                    trace_ref=trace_ref,
                    progress=progress,
                    payload=payload,
                )
                return
            except Exception as exc:
                logger.warning(
                    "同步遥测阶段失败已降级 execution=%s: %s", execution_id, exc
                )
                outcome.telemetry_status = "PENDING"
                outcome.telemetry_next_retry_at = now() + timedelta(
                    seconds=delays[0] + random.uniform(0.0, 2.0)
                )
                payload = {
                    "last_error": f"{type(exc).__name__}: {exc}"[:2000],
                    "provider_id": provider_id,
                }
                if not async_enabled:
                    payload["pending_sync_fallback"] = True
                await self._save_telemetry_root(
                    execution_id=execution_id,
                    project_id=project_id,
                    trace_ref=trace_ref,
                    progress=progress,
                    payload=payload,
                )
                return
            if result is None:
                # Provider 槽位拥塞：阶段 A 立即降级，绝不阻断判分；无异步管线时
                # 记录标记，交给阶段 B 补跑 collect_session_sync。
                logger.info("Provider 槽位拥塞，同步遥测已降级 execution=%s", execution_id)
                outcome.telemetry_status = "PENDING"
                outcome.telemetry_next_retry_at = now() + timedelta(
                    seconds=delays[0] + random.uniform(0.0, 2.0)
                )
                payload = {
                    "last_error": "Provider 并发槽位已满，阶段 A 已降级为异步回填",
                    "provider_id": provider_id,
                }
                if not async_enabled:
                    payload["pending_sync_fallback"] = True
                await self._save_telemetry_root(
                    execution_id=execution_id,
                    project_id=project_id,
                    trace_ref=trace_ref,
                    progress=progress,
                    payload=payload,
                )
                return

            has_patches = bool(result.patches)
            saved_ok = True
            if has_patches:
                saved_ok = await self._save_telemetry_payload(
                    execution_id=execution_id,
                    project_id=project_id,
                    trace_ref=trace_ref,
                    progress=progress,
                    payload={
                        **telemetry_runner.patches_to_payload(result.patches),
                        "telemetry": {
                            "provider_id": provider_id,
                            "binding": binding,
                            "telemetry_meta": telemetry_runner.result_meta(
                                result,
                                track_keys=sorted(
                                    {
                                        key
                                        for patch in result.patches
                                        for key in patch.tracks
                                    }
                                ),
                            ),
                            "last_error": (
                                result.reason if result.status != "COMPLETE" else None
                            ),
                        },
                    },
                )
            if saved_ok and result.status == "COMPLETE" and not async_enabled:
                outcome.telemetry_status = "ENRICHED"
                outcome.telemetry_next_retry_at = None
            else:
                outcome.telemetry_status = (
                    "PARTIAL" if (has_patches and saved_ok) else "PENDING"
                )
                outcome.telemetry_next_retry_at = now() + timedelta(
                    seconds=delays[0]
                )
        finally:
            if provider_secret_token is not None:
                current_secret_values_var.reset(provider_secret_token)

    async def _save_telemetry_payload(
        self,
        *,
        execution_id: int,
        project_id: int | None,
        trace_ref: str | None,
        progress: _RunProgress | None,
        payload: dict[str, Any],
    ) -> bool:
        if project_id is None or not trace_ref:
            return True
        fence = progress.fence if progress is not None else None
        task_id = progress.task_id if progress is not None else None
        # P1-4：写冷盘前必须校验租约围栏（与 _save_turn / _finalize 同口径）。
        # 阶段 A 的 LLM 判分可能超过租约，记录被回收重排后旧 Worker 绝不能再把
        # 遥测轨迹合并进新持有方的 .json.zst。
        # AUDIT-006：围栏校验改为锁外轻量预检，压缩 / fsync 不再在 FOR UPDATE 持锁
        # 期间执行；回收方接管时会先重置轨迹文件，预检与写盘之间的极短窗口即便
        # 命中，晚到的遥测也会被随后的重置一并清除。
        try:
            ok, reason = await self._precheck_fence(
                execution_id, fence=fence, task_id=task_id
            )
            if not ok:
                logger.warning(
                    "STALE_TELEMETRY_DISCARDED execution=%s reason=%s",
                    execution_id,
                    reason,
                )
                return False
            saved = True
            async with trace_store.write_permit():
                try:
                    await trace_store.save_execution_trace(
                        project_id=int(project_id),
                        execution_id=int(execution_id),
                        task_id=task_id,
                        trace_ref=trace_ref,
                        payload=payload,
                        merge=True,
                        domain_code=current_domain_code_var.get(),
                        stage=current_project_stage_var.get(),
                    )
                except TraceStorageError:
                    saved = False
                    logger.warning(
                        "遥测轨道写盘失败 execution=%s", execution_id, exc_info=True
                    )
            return saved
        except TraceStorageError:
            logger.warning("遥测轨道写盘失败 execution=%s", execution_id, exc_info=True)
            return False

    async def _save_telemetry_root(
        self,
        *,
        execution_id: int,
        project_id: int | None,
        trace_ref: str | None,
        progress: _RunProgress | None,
        payload: dict[str, Any],
    ) -> None:
        await self._save_telemetry_payload(
            execution_id=execution_id,
            project_id=project_id,
            trace_ref=trace_ref,
            progress=progress,
            payload={"telemetry": payload},
        )

    async def _finalize(
        self,
        execution_id: int,
        outcome: RunOutcome,
        ctx: ExecutionContext,
        *,
        progress: _RunProgress | None = None,
    ) -> bool:
        trace_ref = progress.trace_ref if progress is not None else None
        task_id = progress.task_id if progress is not None else None
        fence = progress.fence if progress is not None else None
        # 错误堆栈/裁判/自检/契约诊断可能包含被测接口回显的密钥，落 PG 与推送前统一脱敏。
        secrets = current_secret_values_var.get()
        error_message = redact_secrets(outcome.error_message, secrets)
        redacted_judge_result = redact_secrets(outcome.judge_result, secrets)
        redacted_rule_result = redact_secrets(outcome.rule_result, secrets)
        redacted_answer_grading = redact_secrets(outcome.answer_grading, secrets)
        redacted_fact_results = redact_secrets(outcome.fact_results, secrets)
        redacted_diagnostics = redact_secrets(outcome.diagnostics, secrets)
        redacted_self_check = (
            redact_secrets(outcome.self_check.to_dict(), secrets)
            if outcome.self_check is not None
            else None
        )
        redacted_judges = [
            _redact_judge_outcome(judge, secrets) for judge in outcome.judges
        ]
        redacted_turn_grades = [
            _redact_turn_grade(grade, secrets)
            for grade in (getattr(outcome, "turn_grades", None) or [])
        ]
        # AUDIT-006：终态行锁内只做围栏复核与 DB 列写入；冷盘收口写盘与 Redis epoch
        # 刷新全部移到提交之后，行锁不再被压缩 / fsync 或 Redis 往返拖住。
        async with trace_store.write_permit():
            ok, reason = await self._precheck_fence(
                execution_id, fence=fence, task_id=task_id, active_only=True
            )
            if not ok:
                self._log_stale_finalize(execution_id, outcome.status, reason)
                return False
            record_source: str | None = None
            record_project_id: int | None = None
            async with SessionLocal() as db:
                # 行锁内校验围栏：写路径只更新标量/JSON 列，不读 turns/judges；noload 避免
                # selectin 把已写完的大 JSON 报文再拉一遍。
                record = await self._lock_fenced_record(db, execution_id, fence)
                stale_reason = ""
                if record is None:
                    stale_reason = "fence_mismatch"
                elif str(record.status) not in ACTIVE_EXEC_STATUSES:
                    stale_reason = "terminal_status"
                elif fence is not None and await self._task_abort_intended_db(
                    db, task_id
                ):
                    # AUDIT-061：终态行锁临界区只读 DB 控制位，Redis 往返移到锁外。
                    stale_reason = "task_aborted"
                if stale_reason:
                    await db.rollback()
                    self._log_stale_finalize(execution_id, outcome.status, stale_reason)
                    return False
                record.status = outcome.status
                record.pass_flag = outcome.pass_flag
                record.error_kind = outcome.error_kind
                record.total_score = outcome.total_score
                record.termination_status = outcome.termination_status
                record.turns_used = outcome.turns_used
                record.latency_ms = outcome.latency_ms
                record.ttft_ms = outcome.ttft_ms
                record.simulator_tokens = outcome.simulator_tokens
                record.judge_tokens = outcome.judge_tokens
                record.rule_result = redacted_rule_result
                record.judge_result = redacted_judge_result
                record.simulator_template_version = ctx.simulator_prompt_version
                record.judge_template_version = ctx.judge_prompt_version
                record.error_message = error_message
                record.grading_mode = outcome.grading_mode
                record.answer_grading = redacted_answer_grading
                record.fact_results = redacted_fact_results
                record.diagnostics = redacted_diagnostics
                record.lucky_pass = outcome.lucky_pass
                record.root_cause = outcome.root_cause
                record.first_error_turn = outcome.first_error_turn
                record.grader_version = outcome.grader_version
                record.as_of = outcome.as_of
                # ARCH-006：仅落 3 个调度列；轨道明细全部在冷盘 .json.zst
                record.telemetry_status = outcome.telemetry_status
                record.telemetry_attempts = outcome.telemetry_attempts
                record.telemetry_next_retry_at = outcome.telemetry_next_retry_at
                record.self_check = redacted_self_check
                record.finished_at = now()
                # 子表幂等替换：同一事务内先清理旧尝试残留行，再写入本次结果，
                # 避免租约回收后新旧 Worker 各写一份 FactResult / JudgeResult。
                await db.execute(
                    delete(FactResult).where(FactResult.execution_id == execution_id)
                )
                await db.execute(
                    delete(JudgeResult).where(JudgeResult.execution_id == execution_id)
                )
                # P1-04：子表必须与 JSON 冗余列使用同一份已脱敏结果，避免目标回显的
                # Token/Cookie 明文进入 PostgreSQL；字段构造前再做一次兜底脱敏。
                for raw_item in redacted_fact_results or []:
                    item = redact_secrets(raw_item, secrets)
                    db.add(
                        FactResult(
                            execution_id=execution_id,
                            fact_id=str(item.get("fact_id") or "")[:64],
                            kind=str(item.get("kind") or "scalar")[:16],
                            label=(str(item.get("label"))[:200] if item.get("label") else None),
                            expected=_json_value(item.get("expected")),
                            actual=_json_value(item.get("actual")),
                            passed=bool(item.get("passed")),
                            reason=(str(item.get("reason"))[:512] if item.get("reason") else None),
                            evidence_ref=(
                                str(item.get("evidence_ref"))[:256]
                                if item.get("evidence_ref")
                                else None
                            ),
                            is_gate=bool(item.get("is_gate", True)),
                        )
                    )
                for judge in redacted_judges:
                    db.add(
                        JudgeResult(
                            execution_id=execution_id,
                            model_config_id=judge.model_id,
                            model_name=judge.model_name,
                            pass_flag=judge.pass_flag,
                            total_score=judge.total_score,
                            dimension_scores=judge.dimension_scores,
                            error_tags=judge.error_tags,
                            reason=judge.reason,
                            raw_response=judge.raw_response,
                            judge_prompt=judge.judge_prompt,
                            prompt_tokens=judge.prompt_tokens,
                            completion_tokens=judge.completion_tokens,
                            turn_index=judge.turn_index,
                        )
                    )
                # 静态多轮逐轮裁决：同一围栏事务内更新各轮 TurnTrace 5 个判分裂。
                # 质量分不可用（该轮裁判全部失败）时 5 列保持 NULL，绝不写伪 0 分。
                for grade in redacted_turn_grades:
                    turn_values = (
                        {
                            "judge_score": None,
                            "judge_pass": None,
                            "dimension_scores": None,
                            "error_tags": None,
                            "judge_reason": None,
                        }
                        if grade.total_score is None
                        else {
                            "judge_score": grade.total_score,
                            "judge_pass": grade.pass_flag,
                            "dimension_scores": grade.dimension_scores,
                            "error_tags": grade.error_tags,
                            "judge_reason": grade.reason,
                        }
                    )
                    await db.execute(
                        update(TurnTrace)
                        .where(
                            TurnTrace.execution_id == execution_id,
                            TurnTrace.turn_index == grade.turn_index,
                        )
                        .values(**turn_values)
                    )
                for turn_idx, cp_result in (getattr(outcome, "turn_checkpoints", None) or {}).items():
                    await db.execute(
                        update(TurnTrace)
                        .where(
                            TurnTrace.execution_id == execution_id,
                            TurnTrace.turn_index == int(turn_idx),
                        )
                        .values(checkpoint_result=redact_secrets(cp_result, secrets))
                    )
                record_source = str(getattr(record, "source", "") or "")
                record_project_id = (
                    int(record.project_id)
                    if getattr(record, "project_id", None) is not None
                    else None
                )
                record_case_id = (
                    int(record.case_id)
                    if getattr(record, "case_id", None) is not None
                    else None
                )
                record_environment_id = (
                    int(record.environment_id)
                    if getattr(record, "environment_id", None) is not None
                    else None
                )
                # ARCH-010：与终态同一事务内更新执行态读模型（SANDBOX / 未判定不进入统计），
                # 避免提交后再开事务与用例删除清理互相争锁。
                if (
                    record_source != ExecutionSource.SANDBOX.value
                    and outcome.pass_flag is not None
                    and record_case_id is not None
                ):
                    await _refresh_exec_stat_quietly(
                        db,
                        project_id=record_project_id,
                        case_id=record_case_id,
                        environment_id=record_environment_id,
                        commit=False,
                    )
                await db.commit()
            # 行锁已释放：执行轨迹收口（状态 / meta 合并压实）在锁外完成。
            if trace_ref:
                project_id = record_project_id or current_project_id()
                if project_id is not None:
                    try:
                        ref = await trace_store.append_or_save_execution_trace(
                            project_id=int(project_id),
                            execution_id=int(execution_id),
                            task_id=task_id,
                            trace_ref=trace_ref,
                            domain_code=current_domain_code_var.get(),
                            stage=current_project_stage_var.get(),
                            payload={
                                "status": outcome.status,
                                "pass_flag": outcome.pass_flag,
                                "total_score": outcome.total_score,
                                "finished_at": now().isoformat(timespec="seconds"),
                                "meta": {
                                    "status": outcome.status,
                                    "turns_used": outcome.turns_used,
                                    "latency_ms": outcome.latency_ms,
                                    "error_message": error_message,
                                },
                            },
                        )
                        trace_ref = ref.ref
                    except TraceStorageError:
                        if not settings.trace_inline_fallback:
                            raise
                        logger.warning(
                            "执行轨迹收口写盘失败 execution=%s", execution_id
                        )
            if record_source != ExecutionSource.SANDBOX.value:
                if record_project_id is not None:
                    await read_cache.bump_epoch("stats_p", record_project_id)
                await read_cache.bump_epoch("overview", "global")
        await _publish_execution_event(
            execution_id,
            event_type="status",
            status=outcome.status,
            turns_used=outcome.turns_used,
            pass_flag=outcome.pass_flag,
            total_score=outcome.total_score,
            termination_status=outcome.termination_status,
            error_message=error_message,
            self_check_status=(
                outcome.self_check.status if outcome.self_check is not None else None
            ),
        )
        # P1-05：阶段 A 已收敛（同步完成 / 未启用 / 无异步待办）时不再需要
        # 运行期密钥旁路文件；仅 PENDING/PARTIAL 保留给阶段 B 消费。
        if outcome.telemetry_status not in {"PENDING", "PARTIAL"}:
            cleanup_project_id = current_project_id()
            if cleanup_project_id is not None and trace_ref:
                cleanup_domain = current_domain_code_var.get()
                cleanup_stage = current_project_stage_var.get()
                # R1-A27：同步直接 ENRICHED 也会在阶段 A 删除旁路文件；曾携带运行期
                # 动态密钥时必须在冷盘留下 discarded 标记，供 refresh_guard 拒绝重拉。
                had_secrets = bool(
                    getattr(progress, "has_runtime_secrets", False)
                )
                secrets_unreadable = False
                if not had_secrets:
                    try:
                        had_secrets = bool(
                            await trace_store.read_execution_secrets(
                                project_id=int(cleanup_project_id),
                                ref=trace_ref,
                                domain_code=cleanup_domain,
                                stage=cleanup_stage,
                            )
                        )
                    except RuntimeSecretsReadError:
                        # R1-07：终态已提交后才收口旁路文件；损坏/密钥轮换的 sidecar
                        # 按“存在运行期密钥”保守保留，不向上抛出覆盖 PASS/FAIL，
                        # 也不写 runtime_secrets_discarded 标记。
                        secrets_unreadable = True
                        had_secrets = True
                        logger.warning(
                            "阶段 A 运行期密钥旁路文件不可读，保留旁路文件 execution=%s",
                            execution_id,
                            exc_info=True,
                        )
                if secrets_unreadable:
                    pass
                elif had_secrets:
                    flag_persisted = False
                    try:
                        await trace_store.save_execution_trace(
                            project_id=int(cleanup_project_id),
                            execution_id=int(execution_id),
                            task_id=task_id,
                            trace_ref=trace_ref,
                            payload={"telemetry": {"runtime_secrets_discarded": True}},
                            merge=True,
                            domain_code=cleanup_domain,
                            stage=cleanup_stage,
                        )
                        flag_persisted = True
                    except TraceStorageError:
                        logger.warning(
                            "阶段 A 运行期密钥丢弃标记写盘失败 execution=%s",
                            execution_id,
                            exc_info=True,
                        )
                    # R2-A30：仅 flag 成功落盘后才删 secrets，失败保留旁路文件由守卫拒绝重拉
                    if flag_persisted:
                        await trace_store.delete_execution_secrets(
                            project_id=int(cleanup_project_id),
                            ref=trace_ref,
                            domain_code=cleanup_domain,
                            stage=cleanup_stage,
                        )
                else:
                    await trace_store.delete_execution_secrets(
                        project_id=int(cleanup_project_id),
                        ref=trace_ref,
                        domain_code=cleanup_domain,
                        stage=cleanup_stage,
                    )
        return True

    async def _mark_error(
        self,
        execution_id: int,
        exc: Exception,
        *,
        turns_used: int = 0,
        latency_ms: float | None = None,
        simulator_tokens: int = 0,
        judge_tokens: int = 0,
        progress: _RunProgress | None = None,
    ) -> None:
        message = redact_secrets(
            f"{type(exc).__name__}: {exc}", current_secret_values_var.get()
        )
        async with SessionLocal() as db:
            record = await self._lock_fenced_record(
                db, execution_id, progress.fence if progress is not None else None
            )
            if record is None:
                # 已被回收重排 / 已终止 / 租约易主：晚到的错误不得覆盖新持有方状态。
                await db.rollback()
                logger.warning(
                    "STALE_RESULT_DISCARDED execution=%s reason=error_after_fence_loss",
                    execution_id,
                )
                return
            if str(record.status) not in ACTIVE_EXEC_STATUSES:
                # R1-07：终态已提交后的异常不得覆盖已收口的 PASS/FAIL/ABORTED。
                await db.rollback()
                logger.warning(
                    "STALE_RESULT_DISCARDED execution=%s status=%s reason=error_after_terminal",
                    execution_id,
                    record.status,
                )
                return
            record.status = ExecutionStatus.ERROR
            record.pass_flag = False
            record.termination_status = TerminationStatus.ERROR
            record.turns_used = turns_used
            if latency_ms is not None:
                record.latency_ms = latency_ms
            record.simulator_tokens = simulator_tokens
            if judge_tokens:
                record.judge_tokens = judge_tokens
            record.error_kind = classify_exception(exc)
            record.error_message = message[:4000]
            record.finished_at = now()
            error_source = str(getattr(record, "source", "") or "")
            error_project_id = (
                int(record.project_id)
                if getattr(record, "project_id", None) is not None
                else None
            )
            error_case_id = (
                int(record.case_id)
                if getattr(record, "case_id", None) is not None
                else None
            )
            error_environment_id = (
                int(record.environment_id)
                if getattr(record, "environment_id", None) is not None
                else None
            )
            if (
                error_source != ExecutionSource.SANDBOX.value
                and error_case_id is not None
            ):
                await _refresh_exec_stat_quietly(
                    db,
                    project_id=error_project_id,
                    case_id=error_case_id,
                    environment_id=error_environment_id,
                    commit=False,
                )
            await db.commit()
        await _publish_execution_event(
            execution_id,
            event_type="status",
            status=ExecutionStatus.ERROR.value,
            pass_flag=False,
            error_message=message[:4000],
        )

    async def _mark_aborted(
        self,
        execution_id: int,
        *,
        turns_used: int = 0,
        latency_ms: float | None = None,
        simulator_tokens: int = 0,
        judge_tokens: int = 0,
        progress: _RunProgress | None = None,
    ) -> None:
        async with SessionLocal() as db:
            record = await self._lock_fenced_record(
                db, execution_id, progress.fence if progress is not None else None
            )
            if record is None:
                await db.rollback()
                logger.warning(
                    "STALE_RESULT_DISCARDED execution=%s reason=abort_after_fence_loss",
                    execution_id,
                )
                return
            if str(record.status) not in ACTIVE_EXEC_STATUSES:
                # ARCH-008 P1-2：终态提交后的取消信号晚到（批量续租缺失 / 控制面
                # 终止轮询）绝不允许把已收口的 PASS/FAIL/ERROR/ABORTED 覆盖为 ABORTED。
                await db.rollback()
                logger.warning(
                    "STALE_RESULT_DISCARDED execution=%s status=%s reason=abort_after_terminal",
                    execution_id,
                    record.status,
                )
                return
            record.status = ExecutionStatus.ABORTED
            # AUDIT-022：ABORTED 属人工终止而非被测 Agent 失败，pass_flag 必须为 NULL，
            # 否则所有按 pass_flag 聚合的通过率接口会把被终止用例计入失败分母。
            record.pass_flag = None
            # R3-P2-01：显式清空 error_kind，确保“主动终止”的终态稳定为
            # ABORTED / pass_flag=NULL / error_kind=NULL / error_message='任务被终止'，
            # 不会因复用的会话对象残留旧 error_kind 而与硬超时收口混淆。
            record.error_kind = None
            record.turns_used = turns_used
            if latency_ms is not None:
                record.latency_ms = latency_ms
            record.simulator_tokens = simulator_tokens
            if judge_tokens:
                record.judge_tokens = judge_tokens
            record.error_message = "任务被终止"
            record.finished_at = now()
            await db.commit()
        await _publish_execution_event(
            execution_id,
            event_type="status",
            status=ExecutionStatus.ABORTED.value,
            error_message="任务被终止",
        )

    # ------------------------------------------------------------------ #
    # 工具
    # ------------------------------------------------------------------ #
    @staticmethod
    def _build_record(
        turn_index: int,
        query: str,
        input_source: str,
        response: TargetResponse,
        rule: RuleResult | None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        # 会话痕迹记录的是「本轮实际生效的会话值」：
        # CLIENT_GENERATED 为请求侧生成值，SERVER_RETURNED 采纳响应回填值。
        return {
            "turn_index": turn_index,
            "query": query,
            "input_source": input_source,
            "request_payload": response.request_payload,
            "response_raw": response.response_payload,
            "final_answer": response.final_answer,
            "session_id": session_id if session_id is not None else response.session_id,
            "intent": response.intent,
            "generated_sql": response.generated_sql,
            "api_params": response.api_params,
            "raw_db_data": response.raw_db_data,
            "tool_calls": response.tool_calls,
            "ttft_ms": response.ttft_ms,
            "latency_ms": response.latency_ms,
            "rule_check": rule.to_dict() if rule else None,
        }

    @staticmethod
    def _format_hidden(items: list[dict[str, Any]], released: set[str]) -> str:
        remaining = [item for item in items if str(item.get("key")) not in released]
        if not remaining:
            return "（所有隐藏信息均已释放，可直接给出结论）"
        lines: list[str] = []
        for item in remaining:
            hint = item.get("release_hint")
            suffix = f"（仅当对方主动问及「{hint}」时再透露）" if hint else ""
            lines.append(f"- {item.get('key')}: {item.get('content')}{suffix}")
        return "\n".join(lines)

    @staticmethod
    def _detect_released(
        query: str, items: list[dict[str, Any]], released: set[str]
    ) -> list[dict[str, Any]]:
        hits: list[dict[str, Any]] = []
        for item in items:
            key = str(item.get("key"))
            if key in released:
                continue
            content = str(item.get("content") or "")
            hint = str(item.get("release_hint") or "")
            if (content and content in query) or (hint and hint in query):
                hits.append({"key": key, "content": content, "release_hint": hint or None})
        return hits
