"""轻量零重型依赖的 Prometheus 文本指标导出器（ARCH-005 §6.2.3）。

设计要点：

* 不引入 ``prometheus_client`` 等额外依赖，直接输出标准 Prometheus 文本格式；
* 队列深度 / Worker 在途 / 抢占回滚等集群指标在**抓取时**聚合 DB 与 Valkey
  Worker 注册表，天然适配 ``API_WORKERS > 1`` 的多进程部署；
* HTTP 时延与缓存请求为进程内累计指标，由各 API 进程分别暴露并在 Prometheus
  侧按 job 聚合。
"""

from __future__ import annotations

from collections import Counter
from typing import Any

from sqlalchemy import func, select

from agent_eval.core.config import settings
from agent_eval.core.control_store import control_store
from agent_eval.core.logging import get_logger
from agent_eval.db.session import open_bypass_session
from agent_eval.models.enums import ExecutionStatus
from agent_eval.models.execution import ExecutionRecord

logger = get_logger(__name__)

_orphan_reclaim_total = 0
_cache_requests_total: Counter[tuple[str, str]] = Counter()
_http_requests_total: Counter[tuple[str, str, int]] = Counter()
_http_duration_sum: dict[tuple[str, str, int], float] = {}


def record_orphan_reclaim(count: int) -> None:
    global _orphan_reclaim_total
    if count > 0:
        _orphan_reclaim_total += int(count)


def record_cache_request(domain: str, result: str) -> None:
    _cache_requests_total[(str(domain), str(result))] += 1


def record_http_request(
    method: str, path: str, status_code: int, duration_seconds: float
) -> None:
    key = (str(method), str(path), int(status_code))
    _http_requests_total[key] += 1
    _http_duration_sum[key] = _http_duration_sum.get(key, 0.0) + float(
        duration_seconds
    )


def reset_for_tests() -> None:
    global _orphan_reclaim_total
    _orphan_reclaim_total = 0
    _cache_requests_total.clear()
    _http_requests_total.clear()
    _http_duration_sum.clear()


def _escape(value: Any) -> str:
    return (
        str(value)
        .replace("\\", "\\\\")
        .replace("\n", "\\n")
        .replace('"', '\\"')
    )


def _labels(**labels: Any) -> str:
    if not labels:
        return ""
    body = ",".join(f'{key}="{_escape(value)}"' for key, value in labels.items())
    return "{" + body + "}"


async def _queue_depth_by_stage() -> dict[str, int]:
    try:
        async with open_bypass_session() as db:
            rows = (
                await db.execute(
                    select(
                        ExecutionRecord.project_stage,
                        func.count(ExecutionRecord.id),
                    )
                    .where(ExecutionRecord.status == ExecutionStatus.QUEUED.value)
                    .group_by(ExecutionRecord.project_stage)
                )
            ).all()
        return {str(stage or "ALL"): int(count) for stage, count in rows}
    except Exception:
        logger.warning("聚合队列深度指标失败", exc_info=True)
        return {}


async def _worker_metrics() -> tuple[dict[str, int], int]:
    """返回 (按阶段在途数, 集群抢占回滚累计)。"""
    try:
        workers = await control_store.list_workers()
    except Exception:
        logger.warning("聚合 Worker 指标失败", exc_info=True)
        return {}, 0
    in_flight: dict[str, int] = {}
    rollback = 0
    for worker in workers:
        stage = str(worker.get("stage") or "ALL")
        try:
            in_flight[stage] = in_flight.get(stage, 0) + int(
                worker.get("in_flight") or 0
            )
        except (TypeError, ValueError):
            continue
        try:
            rollback += int(worker.get("claim_rollback_total") or 0)
        except (TypeError, ValueError):
            continue
    return in_flight, rollback


async def render_metrics() -> str:
    """输出 Prometheus 文本指标（抓取时聚合集群状态）。"""
    lines: list[str] = []

    lines.append("# HELP agent_eval_queue_depth 当前 QUEUED 用例数（按阶段）。")
    lines.append("# TYPE agent_eval_queue_depth gauge")
    for stage, depth in sorted((await _queue_depth_by_stage()).items()):
        lines.append(f"agent_eval_queue_depth{_labels(stage=stage)} {depth}")

    in_flight, rollback = await _worker_metrics()

    lines.append("# HELP agent_eval_worker_in_flight Worker 在途用例数（按阶段）。")
    lines.append("# TYPE agent_eval_worker_in_flight gauge")
    for stage, count in sorted(in_flight.items()):
        lines.append(f"agent_eval_worker_in_flight{_labels(stage=stage)} {count}")

    lines.append("# HELP agent_eval_claim_rollback_total 软抢占后按围栏回滚为 QUEUED 的累计次数。")
    lines.append("# TYPE agent_eval_claim_rollback_total counter")
    lines.append(f"agent_eval_claim_rollback_total {rollback}")

    lines.append("# HELP agent_eval_orphan_reclaim_total 孤儿租约回收累计次数（本进程）。")
    lines.append("# TYPE agent_eval_orphan_reclaim_total counter")
    lines.append(f"agent_eval_orphan_reclaim_total {_orphan_reclaim_total}")

    lines.append(
        "# HELP agent_eval_cache_requests_total 读缓存请求数（按域与结果）。"
    )
    lines.append("# TYPE agent_eval_cache_requests_total counter")
    for (domain, result), count in sorted(_cache_requests_total.items()):
        lines.append(
            f"agent_eval_cache_requests_total{_labels(domain=domain, result=result)} {count}"
        )

    lines.append(
        "# HELP agent_eval_http_request_duration_seconds HTTP 请求耗时（按路由/状态码累计）。"
    )
    lines.append("# TYPE agent_eval_http_request_duration_seconds summary")
    for (method, path, status_code), count in sorted(_http_requests_total.items()):
        labels = _labels(method=method, path=path, status=status_code)
        lines.append(f"agent_eval_http_request_duration_seconds_count{labels} {count}")
        lines.append(
            "agent_eval_http_request_duration_seconds_sum"
            f"{labels} {_http_duration_sum.get((method, path, status_code), 0.0):.6f}"
        )
    return "\n".join(lines) + "\n"


def metrics_enabled() -> bool:
    return bool(settings.metrics_enabled)
