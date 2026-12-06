"""取数能力执行与取证：内部链路复用，外部 endpoint 由数据源配置决定。"""

from __future__ import annotations

from time import perf_counter
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.core.exceptions import NotFoundError, ValidationError
from agent_eval.models.capability import Capability, DataSource
from agent_eval.models.gold_query import GoldQuery
from agent_eval.services.capability.executors.base import (
    CapabilityExecutorError,
    ExecutionResult,
)
from agent_eval.services.capability.factory import build_executor
from agent_eval.services.capability.placeholders import (
    redact_secrets,
    render_env_placeholders,
)


async def probe_data_source(
    source: DataSource, *, env_vars: dict[str, str] | None = None
) -> dict[str, Any]:
    """探活并返回可落库的探测结果（支持环境变量占位符渲染）。"""
    started = perf_counter()
    try:
        executor = (
            build_executor(source, env_vars=env_vars)
            if env_vars
            else build_executor(source)
        )
        health = await executor.health()
        meta = await executor.meta()
    except CapabilityExecutorError as exc:
        return {
            "ok": False,
            "status": "FAILED",
            "latency_ms": round((perf_counter() - started) * 1000, 2),
            "message": exc.message,
            "meta": exc.to_dict(),
        }
    except Exception as exc:  # pragma: no cover - 兜底防御
        return {
            "ok": False,
            "status": "FAILED",
            "latency_ms": round((perf_counter() - started) * 1000, 2),
            "message": f"{type(exc).__name__}: {exc}",
            "meta": None,
        }
    return {
        "ok": True,
        "status": "OK",
        "latency_ms": round((perf_counter() - started) * 1000, 2),
        "message": "探活成功",
        "meta": {"health": health, "meta": meta},
    }


def bind_params(
    capability: Capability,
    params: dict[str, Any] | None,
    context: dict[str, Any] | None,
) -> dict[str, Any]:
    """context 槽位 → 查询参数 的机械映射；显式 params 优先。"""
    bound = dict(params or {})
    for slot, param in (capability.param_binding or {}).items():
        if context and slot in context and param not in bound:
            bound[str(param)] = context[slot]
    return bound


async def resolve_capability_source(
    db: AsyncSession, capability: Capability, source: DataSource
) -> DataSource:
    """ARCH-001 §4.1 逻辑编码路由。

    配置了 ``source_code``（或回退 ``source_id`` 对应 ``DataSource.code``）时，按
    ``STAGE > DOMAIN > PLATFORM`` 就近路由到当前阶段的同名 ``DataSource``：
    逻辑一次维护、物理库与密钥彻底隔离（DEV 连开发库、QA 连测试库）。
    """
    from agent_eval.core.asset_scope import resolve_l2_by_code
    from agent_eval.db.session import current_domain_id, current_project_id

    logical_code = (capability.source_code or source.code or "").strip()
    if not logical_code:
        return source
    try:
        routed = await resolve_l2_by_code(
            db,
            DataSource,
            DataSource.code,
            logical_code,
            project_id=capability.project_id or current_project_id(),
            domain_id=capability.domain_id or current_domain_id(),
        )
    except AttributeError:
        # 非数据库会话的执行上下文（如离线测试替身）无法路由，沿用原绑定
        return source
    if routed is not None and routed.is_active:
        return routed
    return source


async def resolve_capability_datasource(db: AsyncSession, capability: Capability) -> DataSource | None:
    """解析能力当前阶段应使用的物理数据源（P0-09）。

    优先按 ``capability.source_code`` 走 ``STAGE > DOMAIN > PLATFORM`` 就近路由（逻辑编码路由，
    不依赖任何私有 STAGE ``source_id``，因此不会因 DEV 数据源在 QA 的 RLS 不可见而失败）；
    仅当 ``source_code`` 为空时才按 ``source_id`` 回退并经 :func:`resolve_capability_source` 路由。
    """
    from agent_eval.core.asset_scope import resolve_l2_by_code
    from agent_eval.db.session import current_domain_id, current_project_id

    logical_code = (capability.source_code or "").strip()
    if logical_code:
        try:
            routed = await resolve_l2_by_code(
                db,
                DataSource,
                DataSource.code,
                logical_code,
                project_id=capability.project_id or current_project_id(),
                domain_id=capability.domain_id or current_domain_id(),
            )
        except (AttributeError, TypeError):
            # 非数据库会话的执行上下文（如离线测试替身）无法路由，沿用原绑定
            routed = None
        if routed is not None:
            return routed
    if not capability.source_id:
        return None
    bound = await db.get(DataSource, capability.source_id)
    if bound is None:
        return None
    return await resolve_capability_source(db, capability, bound)


async def execute_capability(
    db: AsyncSession,
    capability: Capability,
    *,
    case_id: int,
    params: dict[str, Any] | None = None,
    context: dict[str, Any] | None = None,
    fact_ids: list[str] | None = None,
    session_id: str | None = None,
    max_rows: int | None = None,
    timeout_seconds: float | None = None,
    env_vars: dict[str, str] | None = None,
    secret_values: set[str] | None = None,
) -> tuple[ExecutionResult, GoldQuery]:
    """执行能力模板并生成一条可审计的 GoldQuery。"""
    if not capability.is_active:
        raise ValidationError("能力已停用，不能执行")
    if not capability.query_text:
        raise ValidationError("能力未配置查询模板")
    source = await resolve_capability_datasource(db, capability)
    if source is None:
        raise ValidationError("能力未绑定有效数据源")
    if not source.is_active:
        raise ValidationError("数据源已停用")

    executor = (
        build_executor(source, env_vars=env_vars)
        if env_vars
        else build_executor(source)
    )
    bound = bind_params(capability, params, context)
    cap_id = capability.id
    cap_version = capability.version
    cap_query = render_env_placeholders(capability.query_text, env_vars or {})
    redacted_bound = redact_secrets(bound, secret_values or set())
    effective_max_rows = max_rows or source.max_rows
    effective_timeout = timeout_seconds or source.timeout_seconds
    source_tool_version = source.tool_version
    # 发起外部取数网络 I/O 前释放数据库连接
    if hasattr(db, "rollback"):
        await db.rollback()
    result = await executor.execute(
        cap_query,
        bound,
        session_id=session_id,
        max_rows=effective_max_rows,
        timeout_seconds=effective_timeout,
    )
    # R2 FINAL-14：query_text 已渲染环境变量，可能含密钥明文，必须与 result_preview/rows 同口径脱敏后落库。
    secrets = secret_values or set()
    gold = GoldQuery(
        case_id=case_id,
        capability_id=cap_id,
        capability_version=cap_version,
        origin="CAPABILITY",
        fact_ids=list(fact_ids or []),
        template_params=redacted_bound,
        query_text=redact_secrets(cap_query, secrets),
        columns=list(result.columns),
        rows=redact_secrets(list(result.rows), secrets),
        row_count=int(result.row_count or len(result.rows)),
        truncated=bool(result.truncated),
        executor_version=result.executor_version or source_tool_version,
    )
    db.add(gold)
    await db.flush()
    return result, gold


async def get_gold_query(db: AsyncSession, gold_id: int) -> GoldQuery:
    gold = await db.get(GoldQuery, gold_id)
    if gold is None:
        raise NotFoundError("取证记录不存在")
    return gold
