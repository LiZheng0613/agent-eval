"""域 3：批量任务与定时计划全生命周期（6 个工具）。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any, Literal

from mcp.server.fastmcp import Context, FastMCP
from mcp.types import ToolAnnotations

from agent_eval.core.config import settings
from agent_eval.mcp.client import InternalBackendClient
from agent_eval.mcp.confirm import ensure_confirmed
from agent_eval.mcp.formatter import pagination, resource_ref, web_url
from agent_eval.mcp.schemas import McpToolResult
from agent_eval.mcp.tools import (
    guarded,
    page_params,
    project_scope,
    require,
)

#: 需要服务端两阶段确认的动作（R2 FINAL-29 / AUDIT-031 / MCP-03）
#: * 终止任务与停止计划（整链终止）会取消在途用例且不可撤销；
#: * 启动 / 立即触发 / 续做 / 失败重跑 / 续轮 / 用例重试会向被测环境发起真实调用并产生费用。
_CONFIRM_REQUIRED_ACTIONS = frozenset(
    {
        "abort",
        "stop_plan",
        "start",
        "run_now",
        "resume",
        "retry_failed",
        "continue_rounds",
        "retry_cases",
        "retry_case",
    }
)
_CONFIRM_SUMMARIES: dict[str, str] = {
    "abort": "终止任务 {task_id}（在途用例将被取消，不可撤销）",
    "stop_plan": "停止任务 {task_id} 的定时计划（整链终止，不可撤销）",
    "start": "启动任务 {task_id}（将向被测环境发起真实调用）",
    "run_now": "立即触发任务 {task_id}（将向被测环境发起真实调用）",
    "resume": "续做任务 {task_id}（将向被测环境发起真实调用）",
    "retry_failed": "重跑任务 {task_id} 的失败用例（将向被测环境发起真实调用）",
    "continue_rounds": "为任务 {task_id} 续加执行轮次（将向被测环境发起真实调用）",
    "retry_cases": "重试任务 {task_id} 的指定用例（将向被测环境发起真实调用）",
    "retry_case": "重试用例 {case_id}（将向被测环境发起真实调用）",
}
_READ = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)
_WRITE = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=False,
    openWorldHint=True,
)
_CONTROL = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=True,
    idempotentHint=False,
    openWorldHint=True,
)
_RUNTIME_UPDATE = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=True,
)
_TERMINAL_STATUSES = {"COMPLETED", "ABORTED", "FAILED"}
_ERROR_STATUSES = {
    "ERROR",
    "FAILED",
    "ABORTED",
    "MAX_TURNS_EXCEEDED",
    "REPETITION_ABORT",
}

ProgressReporter = Callable[[float, str | None], Awaitable[None]]


async def list_tasks(
    client: InternalBackendClient,
    *,
    status: str | None = None,
    schedule_type: str | None = None,
    keyword: str | None = None,
    include_runs: bool = False,
    page: int = 1,
    page_size: int = 20,
) -> McpToolResult:
    safe_page, safe_size = page_params(page, page_size, max_page_size=50)
    data = await client.request_json(
        "GET",
        "/tasks",
        params={
            "status": status,
            "schedule_type": schedule_type,
            "keyword": keyword,
            "include_runs": include_runs,
            "page": safe_page,
            "page_size": safe_size,
        },
    )
    items = (data or {}).get("items", [])
    total = int((data or {}).get("total", 0))
    return McpToolResult(
        summary=f"共 {total} 个任务/计划，本页 {len(items)} 个",
        data={"items": items},
        pagination=pagination(safe_page, safe_size, total),
        web_url=web_url("/tasks"),
        hints=["用 get_task_progress 查看实时指标，用 control_task 控制生命周期"],
    )


async def create_task(
    client: InternalBackendClient,
    *,
    name: str,
    description: str | None = None,
    case_scope: str = "SELECTED",
    case_ids: list[int] | None = None,
    environment_id: int | None = None,
    concurrency: int = 3,
    qps_limit: float = 5.0,
    retry_on_error: bool = True,
    max_error_retries: int = 2,
    enable_self_check: bool = False,
    schedule_type: str = "IMMEDIATE",
    scheduled_at: str | None = None,
    schedule_time: str | None = None,
    schedule_weekdays: list[int] | None = None,
    repeat_rounds: int = 1,
    auto_start: bool = True,
    confirm_token: str | None = None,
) -> McpToolResult:
    payload: dict[str, Any] = {
        "name": name,
        "description": description,
        "case_scope": case_scope,
        "case_ids": case_ids or [],
        "environment_id": environment_id,
        "concurrency": concurrency,
        "qps_limit": qps_limit,
        "retry_on_error": retry_on_error,
        "max_error_retries": max_error_retries,
        "enable_self_check": enable_self_check,
        "schedule_type": schedule_type,
        "scheduled_at": scheduled_at,
        "schedule_time": schedule_time,
        "schedule_weekdays": schedule_weekdays or [],
        "repeat_rounds": repeat_rounds,
        "auto_start": auto_start,
    }
    if schedule_type == "IMMEDIATE" and auto_start:
        # MCP-03 / R2-A37：立即执行的任务会马上向被测环境发起真实调用，必须两阶段确认；
        # 指纹与预览都绑定完整 payload，严禁 stage1 后篡改并发 / 限流 / 重试等参数复用 token。
        immediate_params = dict(payload)

        async def _immediate_preview() -> Any:
            return dict(immediate_params)

        pending = await ensure_confirmed(
            tool_name="create_task",
            action="create_immediate",
            params=immediate_params,
            confirm_token=confirm_token,
            preview_factory=_immediate_preview,
            summary=f"创建并立即执行任务「{name}」（将向被测环境发起真实调用）",
            web_url=web_url("/tasks"),
            hints=[
                "如不希望立即执行，可改用 schedule_type=SCHEDULED 或传 auto_start=False 后再手动启动",
                "确认任务名称、用例范围与环境无误后，携带 confirm_token 重新调用",
            ],
        )
        if pending is not None:
            return pending
    data = await client.request_json("POST", "/tasks", json_body=payload)
    task_id = data.get("id") if isinstance(data, dict) else None
    return McpToolResult(
        summary=(
            f"已创建任务 {task_id}（{schedule_type}），"
            f"用例数 {data.get('total_cases', 0) if isinstance(data, dict) else 0}"
        ),
        data={"task": data},
        web_url=web_url(f"/tasks/{task_id}") if task_id else web_url("/tasks"),
        resource_links=(
            [resource_ref(f"agent-eval://tasks/{task_id}", f"任务 {task_id}")]
            if task_id
            else []
        ),
        hints=[
            "任务为异步执行，可调用 get_task_progress 轮询进度（wait_seconds 最多 30 秒）",
        ],
    )


async def task_progress(
    client: InternalBackendClient,
    *,
    task_id: int,
    wait_seconds: int = 0,
    include_runs: bool = False,
    reporter: ProgressReporter | None = None,
) -> McpToolResult:
    safe_wait = max(0, min(int(wait_seconds), 30))
    detail = await client.request_json("GET", f"/tasks/{task_id}")
    elapsed = 0
    while (
        safe_wait > 0
        and elapsed < safe_wait
        and isinstance(detail, dict)
        and detail.get("status") not in _TERMINAL_STATUSES
    ):
        await asyncio.sleep(1)
        elapsed += 1
        detail = await client.request_json("GET", f"/tasks/{task_id}")
        if reporter is not None:
            await reporter(
                elapsed / safe_wait * 100,
                f"任务 {task_id} 状态 {detail.get('status')}",
            )
    metrics = await client.request_json("GET", f"/tasks/{task_id}/metrics")
    runs: Any = None
    if include_runs:
        runs = await client.request_json(
            "GET", f"/tasks/{task_id}/runs", params={"page": 1, "page_size": 10}
        )
    status = detail.get("status") if isinstance(detail, dict) else "UNKNOWN"
    progress = metrics.get("progress") if isinstance(metrics, dict) else None
    return McpToolResult(
        summary=(
            f"任务 {task_id} 当前 {status}"
            + (f"，进度 {progress}%" if progress is not None else "")
            + (f"（已等待 {elapsed}s）" if elapsed else "")
        ),
        data={"task": detail, "metrics": metrics, "runs": runs},
        web_url=web_url(f"/tasks/{task_id}"),
        resource_links=[
            resource_ref(f"agent-eval://tasks/{task_id}", f"任务 {task_id}")
        ],
        hints=["用 get_task_failures 聚合失败与压线用例，或用 control_task 控制任务"],
    )


def collect_task_issues(
    records: list[dict[str, Any]], *, include_borderline: bool
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, int]]:
    """把全量 latest_per_case 记录分类为失败 / 压线，并统计状态分布。"""
    failed: list[dict[str, Any]] = []
    borderline: list[dict[str, Any]] = []
    status_distribution: dict[str, int] = {}
    for item in records:
        status = str(item.get("status") or "UNKNOWN")
        status_distribution[status] = status_distribution.get(status, 0) + 1
        passed = item.get("pass_flag")
        score = item.get("total_score")
        if passed is False or status in _ERROR_STATUSES:
            failed.append(item)
        elif (
            include_borderline
            and passed is True
            and score is not None
            and float(score) < settings.report_borderline_score
        ):
            borderline.append(item)
    return failed, borderline, status_distribution


def paginate_issues(
    failed: list[dict[str, Any]],
    borderline: list[dict[str, Any]],
    *,
    page: int,
    page_size: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """按失败优先的顺序对「失败 + 压线」聚合列表做分页。"""
    combined: list[tuple[str, dict[str, Any]]] = [
        ("failed", item) for item in failed
    ] + [("borderline", item) for item in borderline]
    start = (page - 1) * page_size
    end = start + page_size
    page_items = combined[start:end]
    return (
        [item for kind, item in page_items if kind == "failed"],
        [item for kind, item in page_items if kind == "borderline"],
    )


#: A4-02：``get_task_failures(compact=True)`` 投影字段，对齐 ``CaseExecutionItem``
#: 真实 schema 字段并保留执行 ID / 失败诊断信息；``execution_id`` 为兼容旧 Agent
#: 的别名（值等于 ``id``）。不得包含 ``fail_reason`` 等 schema 不存在字段。
_TASK_FAILURE_COMPACT_FIELDS: tuple[str, ...] = (
    "id",
    "execution_id",
    "task_id",
    "case_id",
    "case_code",
    "case_name",
    "status",
    "pass_flag",
    "total_score",
    "error_kind",
    "error_message",
    "manual_issue_type",
    "manual_root_cause",
    "attempt_no",
    "attempt_count",
    "case_version",
    "turns_used",
    "latency_ms",
    "ttft_ms",
    "started_at",
    "finished_at",
    "self_check_status",
    "marked_at",
    "source",
)


def _compact_failure_item(item: dict[str, Any]) -> dict[str, Any]:
    """把执行明细裁剪为紧凑字段；``execution_id`` 兼容映射到记录 ``id``。"""
    compact = {
        key: item.get(key)
        for key in _TASK_FAILURE_COMPACT_FIELDS
        if key != "execution_id"
    }
    compact["execution_id"] = (
        item.get("id") if item.get("id") is not None else item.get("execution_id")
    )
    return compact


async def task_failures(
    client: InternalBackendClient,
    *,
    task_id: int,
    include_borderline: bool = False,
    include_retry_candidates: bool = True,
    page: int = 1,
    page_size: int = 20,
) -> McpToolResult:
    safe_page, safe_size = page_params(page, page_size, max_page_size=50)
    # 后端 /tasks/{id}/executions 单页最多 200 条。这里先遍历拉全量
    # latest_per_case 记录再在内存聚合，避免只扫描第一页导致漏报失败。
    records: list[dict[str, Any]] = []
    scan_page = 1
    scan_page_size = 200
    # MCP-14：最多扫描 20 页（4000 条），避免超大任务把全部执行记录读入内存
    max_scan_pages = 20
    scan_truncated = False
    total_records = 0
    while scan_page <= max_scan_pages:
        data = await client.request_json(
            "GET",
            f"/tasks/{task_id}/executions",
            params={
                "latest_per_case": True,
                "page": scan_page,
                "page_size": scan_page_size,
            },
        )
        batch = [
            item
            for item in ((data or {}).get("items") or [])
            if isinstance(item, dict)
        ]
        total_records = int((data or {}).get("total", 0))
        records.extend(batch)
        if not batch or len(records) >= total_records:
            break
        scan_page += 1
    else:
        scan_truncated = len(records) < total_records

    failed, borderline, status_distribution = collect_task_issues(
        records, include_borderline=include_borderline
    )
    page_failed, page_borderline = paginate_issues(
        failed, borderline, page=safe_page, page_size=safe_size
    )
    retry_candidates: Any = None
    if include_retry_candidates:
        retry_candidates = await client.request_json(
            "GET", f"/tasks/{task_id}/retry-candidates"
        )
    links = [
        resource_ref(
            f"agent-eval://executions/{item['id']}/trace",
            f"执行 {item['id']} Trace",
        )
        for item in failed[:5]
        if item.get("id") is not None
    ]
    issue_total = len(failed) + len(borderline)
    return McpToolResult(
        summary=(
            f"任务 {task_id} 共扫描 {len(records)} 条最新执行："
            f"失败/异常 {len(failed)} 条"
            + (f"，压线通过 {len(borderline)} 条" if include_borderline else "")
            + f"；本页返回 {len(page_failed) + len(page_borderline)} 条"
        ),
        data={
            "failed": page_failed,
            "borderline": page_borderline,
            "retry_candidates": retry_candidates,
            "counts": {
                "failed": len(failed),
                "borderline": len(borderline),
                "issues": issue_total,
                "scanned_cases": len(records),
            },
            "status_distribution": status_distribution,
            "scan_truncated": scan_truncated,
        },
        pagination=pagination(safe_page, safe_size, issue_total),
        truncated=scan_truncated,
        web_url=web_url(f"/tasks/{task_id}"),
        resource_links=links,
        hints=(
            ["任务执行记录过多，本次仅聚合前 4000 条最新执行；失败/压线计数可能不完整"]
            if scan_truncated
            else ["可对失败用例调用 control_task(action=\"retry_failed\") 重跑"]
        ),
    )


async def _require_task_confirmation(
    client: InternalBackendClient,
    *,
    task_id: int,
    action: str,
    params: dict[str, Any],
    confirm_token: str | None,
    summary: str,
) -> McpToolResult | None:
    """启动 / 终止 / 重跑类动作的统一两阶段确认；返回 ``None`` 表示已确认可继续执行。"""
    return await ensure_confirmed(
        tool_name="control_task",
        action=action,
        params=params,
        confirm_token=confirm_token,
        preview_factory=lambda: client.request_json("GET", f"/tasks/{task_id}"),
        summary=summary,
        web_url=web_url(f"/tasks/{task_id}"),
        hints=["可用 get_task_progress 查看任务当前进度后再确认"],
    )


async def control_task(
    client: InternalBackendClient,
    *,
    task_id: int,
    action: str,
    case_ids: list[int] | None = None,
    case_id: int | None = None,
    confirm_token: str | None = None,
) -> McpToolResult:
    if action == "retry_cases":
        require(case_ids, "retry_cases 需要 case_ids")
        pending = await _require_task_confirmation(
            client,
            task_id=task_id,
            action=action,
            params={"task_id": task_id, "action": action, "case_ids": case_ids},
            confirm_token=confirm_token,
            summary=_CONFIRM_SUMMARIES[action].format(task_id=task_id),
        )
        if pending is not None:
            return pending
        data = await client.request_json(
            "POST", f"/tasks/{task_id}/cases/retry", json_body={"case_ids": case_ids}
        )
    elif action == "retry_case":
        require(case_id, "retry_case 需要 case_id")
        pending = await _require_task_confirmation(
            client,
            task_id=task_id,
            action=action,
            params={"task_id": task_id, "action": action, "case_id": case_id},
            confirm_token=confirm_token,
            summary=_CONFIRM_SUMMARIES[action].format(task_id=task_id, case_id=case_id),
        )
        if pending is not None:
            return pending
        data = await client.request_json(
            "POST", f"/tasks/{task_id}/cases/{case_id}/retry"
        )
    else:
        path_map = {
            "start": "start",
            "run_now": "run-now",
            "abort": "abort",
            "stop_plan": "stop-plan",
            "resume": "resume",
            "retry_failed": "retry-failed",
            "continue_rounds": "continue-rounds",
        }
        suffix = path_map.get(action)
        if suffix is None:
            raise ValueError(f"未知 action: {action}")
        if action in _CONFIRM_REQUIRED_ACTIONS:
            # R2 FINAL-29 / MCP-03：终止会取消全部在途用例；启动与重跑会发起真实调用，均须两阶段确认
            params = {"task_id": task_id, "action": action}
            pending = await _require_task_confirmation(
                client,
                task_id=task_id,
                action=action,
                params=params,
                confirm_token=confirm_token,
                summary=_CONFIRM_SUMMARIES[action].format(task_id=task_id),
            )
            if pending is not None:
                return pending
        data = await client.request_json("POST", f"/tasks/{task_id}/{suffix}")
    return McpToolResult(
        summary=f"任务 {task_id} 已执行 {action} 操作",
        data={"result": data},
        web_url=web_url(f"/tasks/{task_id}"),
        hints=["用 get_task_progress 查看操作后的最新状态"],
    )


async def update_task_config(
    client: InternalBackendClient,
    *,
    task_id: int,
    target: str,
    payload: dict[str, Any] | None = None,
) -> McpToolResult:
    require(payload, f"{target} 需要 payload")
    suffix = "schedule" if target == "schedule" else "runtime-config"
    data = await client.request_json(
        "PUT", f"/tasks/{task_id}/{suffix}", json_body=payload
    )
    target_label = "定时计划" if target == "schedule" else "运行态参数"
    return McpToolResult(
        summary=f"已调整任务 {task_id} 的{target_label}",
        data={"task": data},
        web_url=web_url(f"/tasks/{task_id}"),
    )


def register(mcp: FastMCP, client: InternalBackendClient) -> None:
    @mcp.tool(name="list_tasks", title="任务与计划列表", annotations=_READ)
    async def list_tasks_tool(
        status: str | None = None,
        schedule_type: str | None = None,
        keyword: str | None = None,
        include_runs: bool = False,
        page: int = 1,
        page_size: int = 20,
        project_id: int | None = None,
        project_code: str | None = None,
    ) -> McpToolResult:
        """返回任务状态、chain_status、进度与通过率。"""

        async def _run() -> McpToolResult:
            async with project_scope(project_id, project_code):
                return await list_tasks(
                    client,
                    status=status,
                    schedule_type=schedule_type,
                    keyword=keyword,
                    include_runs=include_runs,
                    page=page,
                    page_size=page_size,
                )

        return await guarded(_run, summary="获取任务列表")

    @mcp.tool(
        name="create_task", title="创建批量任务或定时计划", annotations=_WRITE
    )
    async def create_task_tool(
        name: str,
        description: str | None = None,
        case_scope: Literal["SELECTED", "ALL_ACTIVE"] = "SELECTED",
        case_ids: list[int] | None = None,
        environment_id: int | None = None,
        concurrency: int = 3,
        qps_limit: float = 5.0,
        retry_on_error: bool = True,
        max_error_retries: int = 2,
        enable_self_check: bool = False,
        schedule_type: Literal[
            "IMMEDIATE", "SCHEDULED", "DAILY", "WEEKLY"
        ] = "IMMEDIATE",
        scheduled_at: str | None = None,
        schedule_time: str | None = None,
        schedule_weekdays: list[int] | None = None,
        repeat_rounds: int = 1,
        auto_start: bool = True,
        confirm_token: str | None = None,
        project_id: int | None = None,
        project_code: str | None = None,
    ) -> McpToolResult:
        """支持立即批量回归、连续多轮、定时/每日/每周计划。

        ``schedule_type="IMMEDIATE"`` 且 ``auto_start=True`` 时任务会立即真实执行，
        为两阶段确认：首次调用只返回任务参数预览与 ``confirm_token``，需在 120 秒内携带
        相同参数与 ``confirm_token`` 再次调用才真正创建。
        """
        async def _run() -> McpToolResult:
            async with project_scope(project_id, project_code):
                return await create_task(
                    client,
                    name=name,
                    description=description,
                    case_scope=case_scope,
                    case_ids=case_ids,
                    environment_id=environment_id,
                    concurrency=concurrency,
                    qps_limit=qps_limit,
                    retry_on_error=retry_on_error,
                    max_error_retries=max_error_retries,
                    enable_self_check=enable_self_check,
                    schedule_type=schedule_type,
                    scheduled_at=scheduled_at,
                    schedule_time=schedule_time,
                    schedule_weekdays=schedule_weekdays,
                    repeat_rounds=repeat_rounds,
                    auto_start=auto_start,
                    confirm_token=confirm_token,
                )

        return await guarded(_run, summary="创建任务")

    @mcp.tool(name="get_task_progress", title="任务详情、实时指标与历次运行", annotations=_READ)
    async def get_task_progress(
        ctx: Context,
        task_id: int,
        wait_seconds: int = 0,
        include_runs: bool = False,
        project_id: int | None = None,
        project_code: str | None = None,
    ) -> McpToolResult:
        """wait_seconds>0 时短轮询并上报 MCP Progress，返回分布、时延与 ETA。"""

        async def reporter(progress: float, message: str | None) -> None:
            try:
                await ctx.report_progress(progress, 100, message)
            except Exception:
                return

        async def _progress_with_scope(
            project_id: int | None,
            project_code: str | None,
            task_id: int,
            wait_seconds: int,
            include_runs: bool,
            reporter,
        ) -> McpToolResult:
            async with project_scope(project_id, project_code):
                return await task_progress(
                    client,
                    task_id=task_id,
                    wait_seconds=wait_seconds,
                    include_runs=include_runs,
                    reporter=reporter,
                )

        return await guarded(
            lambda: _progress_with_scope(
                project_id, project_code, task_id, wait_seconds, include_runs, reporter
            ),
            summary="获取任务进度",
        )

    @mcp.tool(
        name="get_task_failures",
        title="任务失败聚类与可重试候选",
        annotations=_READ,
    )
    async def get_task_failures(
        task_id: int,
        include_borderline: bool = False,
        include_retry_candidates: bool = True,
        page: int = 1,
        page_size: int = 20,
        compact: bool = False,
        project_id: int | None = None,
        project_code: str | None = None,
    ) -> McpToolResult:
        """聚合失败/异常/熔断/压线用例明细，附 Trace 链接与可重试分组。"""
        async def _run() -> McpToolResult:
            async with project_scope(project_id, project_code):
                result = await task_failures(
                    client,
                    task_id=task_id,
                    include_borderline=include_borderline,
                    include_retry_candidates=include_retry_candidates,
                    page=page,
                    page_size=page_size,
                )
                if compact and isinstance(result.data, dict):
                    data = dict(result.data)
                    failed = data.get("failed") or []
                    borderline = data.get("borderline") or []
                    data["failed"] = [
                        _compact_failure_item(item)
                        for item in failed[:10]
                        if isinstance(item, dict)
                    ]
                    data["borderline"] = [
                        _compact_failure_item(item)
                        for item in borderline[:5]
                        if isinstance(item, dict)
                    ]
                    result.data = data
                return result

        return await guarded(_run, summary="获取任务失败明细")

    @mcp.tool(name="control_task", title="任务生命周期控制", annotations=_CONTROL)
    async def control_task_tool(
        task_id: int,
        action: Literal[
            "start",
            "run_now",
            "abort",
            "stop_plan",
            "resume",
            "retry_failed",
            "continue_rounds",
            "retry_cases",
            "retry_case",
        ],
        case_ids: list[int] | None = None,
        case_id: int | None = None,
        confirm_token: str | None = None,
        project_id: int | None = None,
        project_code: str | None = None,
    ) -> McpToolResult:
        """覆盖启动、立即触发、终止、停计划、续做、失败重跑与用例重试。

        ``abort`` / ``stop_plan`` 以及启动、重跑类动作（``start`` / ``run_now`` / ``resume`` /
        ``retry_failed`` / ``continue_rounds`` / ``retry_cases`` / ``retry_case``）均为两阶段确认：
        首次调用只返回任务快照与 ``confirm_token``，需在 120 秒内携带相同参数与
        ``confirm_token`` 再次调用才真正执行。
        """
        async def _run() -> McpToolResult:
            async with project_scope(project_id, project_code):
                return await control_task(
                    client,
                    task_id=task_id,
                    action=action,
                    case_ids=case_ids,
                    case_id=case_id,
                    confirm_token=confirm_token,
                )

        return await guarded(_run, summary="任务控制")

    @mcp.tool(
        name="update_task_config", title="调整定时计划或运行态参数", annotations=_RUNTIME_UPDATE
    )
    async def update_task_config_tool(
        task_id: int,
        target: Literal["schedule", "runtime_config"],
        payload: dict[str, Any],
        project_id: int | None = None,
        project_code: str | None = None,
    ) -> McpToolResult:
        """动态调整运行中任务的并发/QPS/重试策略/自检开关或修改周期计划。"""

        async def _run() -> McpToolResult:
            async with project_scope(project_id, project_code):
                return await update_task_config(
                    client, task_id=task_id, target=target, payload=payload
                )

        return await guarded(_run, summary="调整任务配置")
