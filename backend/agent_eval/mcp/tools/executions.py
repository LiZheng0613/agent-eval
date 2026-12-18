"""域 4：全链路 Trace、原始报文、标注与结果导出（5 个工具）。"""

from __future__ import annotations

import json
from typing import Any, Literal
from urllib.parse import urlencode

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from agent_eval.core.config import settings
from agent_eval.mcp.client import BackendError, InternalBackendClient
from agent_eval.mcp.formatter import (
    bounded_payload,
    compact_trace,
    mask_payload,
    pagination,
    resource_ref,
    slice_utf8,
    trace_web_url,
    truncate_utf8,
    web_url,
)
from agent_eval.mcp.schemas import McpToolResult
from agent_eval.mcp.tools import (
    guarded,
    page_params,
    project_scope,
    require,
    unmask_confirmation,
)

_READ = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)
_ANNOTATE = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)
_EXPORT = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)


async def list_executions(
    client: InternalBackendClient,
    *,
    task_id: int | None = None,
    case_id: int | None = None,
    status: str | None = None,
    source: str | None = None,
    pass_flag: bool | None = None,
    hours: int | None = None,
    page: int = 1,
    page_size: int = 20,
    compact: bool = False,
) -> McpToolResult:
    safe_page, safe_size = page_params(page, page_size, max_page_size=100)
    data = await client.request_json(
        "GET",
        "/executions",
        params={
            "task_id": task_id,
            "case_id": case_id,
            "status": status,
            "source": source,
            "pass_flag": pass_flag,
            "hours": hours,
            "page": safe_page,
            "page_size": safe_size,
        },
    )
    items = (data or {}).get("items", [])
    total = int((data or {}).get("total", 0))
    compact_truncated = False
    if compact:
        # R2-A40：对齐 ExecutionListItem / ExecutionDetail 真实 schema 字段。
        keys = (
            "id",
            "task_id",
            "case_id",
            "case_code",
            "status",
            "pass_flag",
            "total_score",
            "turns_used",
            "latency_ms",
            "started_at",
            "finished_at",
            "error_message",
            "error_kind",
            "termination_status",
        )
        if len(items) > 10:
            compact_truncated = True
        items = [{key: item.get(key) for key in keys} for item in items[:10]]
    return McpToolResult(
        summary=f"共 {total} 条执行记录，本页 {len(items)} 条",
        data={"items": items},
        pagination=pagination(safe_page, safe_size, total),
        truncated=compact_truncated,
        web_url=web_url("/trace"),
        hints=[
            "用 get_execution_trace 查看单笔全链路，用 get_execution_raw_excerpt 读原始报文",
            *(
                ["compact 模式仅返回前 10 条；可缩小 page_size 或关闭 compact 获取完整分页"]
                if compact_truncated
                else []
            ),
        ],
    )


async def execution_trace(
    client: InternalBackendClient,
    *,
    execution_id: int,
    include_snapshot: bool = False,
    include_judge_prompts: bool = False,
    compact: bool = False,
) -> McpToolResult:
    detail = await client.request_json("GET", f"/executions/{execution_id}")
    if not isinstance(detail, dict):
        raise BackendError(500, "INVALID_RESPONSE", "执行详情响应格式异常")
    if compact:
        # R2-A40：对齐 ExecutionDetail 真实 schema 字段，不再投影不存在的别名。
        summary_keys = (
            "id",
            "task_id",
            "case_id",
            "case_code",
            "status",
            "pass_flag",
            "total_score",
            "turns_used",
            "max_turns",
            "latency_ms",
            "started_at",
            "finished_at",
            "error_message",
            "error_kind",
            "termination_status",
            "manual_issue_type",
            "manual_root_cause",
        )
        return McpToolResult(
            summary=(
                f"执行 {execution_id}（用例 {detail.get('case_code')}）"
                f"{'通过' if detail.get('pass_flag') else '未通过'}，"
                f"总分 {detail.get('total_score')}"
            ),
            data={"execution": {key: detail.get(key) for key in summary_keys}},
            web_url=trace_web_url(execution_id),
            hints=["需要逐轮证据时使用 compact=False 重新读取"],
        )
    compacted = compact_trace(
        detail,
        include_snapshot=include_snapshot,
        include_judge_prompts=include_judge_prompts,
    )
    data, truncated = bounded_payload(
        compacted, max_bytes=settings.mcp_raw_max_bytes * 4
    )
    verdict = (
        "通过"
        if detail.get("pass_flag") is True
        else ("未通过" if detail.get("pass_flag") is False else "未判定")
    )
    return McpToolResult(
        summary=(
            f"执行 {execution_id}（用例 {detail.get('case_code')}）{verdict}，"
            f"总分 {detail.get('total_score')}"
        ),
        data={"execution": data},
        truncated=truncated,
        web_url=trace_web_url(execution_id),
        resource_links=[
            resource_ref(
                f"agent-eval://executions/{execution_id}/trace",
                f"执行 {execution_id} Trace",
            )
        ],
        hints=[
            "原始请求/响应报文默认不返回，请用 get_execution_raw_excerpt 按轮次分页读取",
        ],
    )


async def raw_excerpt(
    client: InternalBackendClient,
    *,
    execution_id: int,
    turn_index: int = 1,
    section: str = "both",
    offset: int = 0,
    max_bytes: int = 16384,
    mask_secrets: bool = True,
    confirm_token: str | None = None,
) -> McpToolResult:
    if mask_secrets is False:
        # MCP-08：关闭原始报文脱敏必须两阶段确认（门禁放在实现函数内，任何调用路径都无法绕过）
        # R3-A15：section / offset / max_bytes 等完整动作参数纳入确认指纹。
        pending = await unmask_confirmation(
            tool_name="get_execution_raw_excerpt",
            confirm_token=confirm_token,
            target={"execution_id": execution_id, "turn_index": turn_index},
            subject="执行原始报文",
            extra_params={
                "execution_id": execution_id,
                "turn_index": turn_index,
                "section": section,
                "offset": offset,
                "max_bytes": max_bytes,
            },
        )
        if pending is not None:
            return pending
    raw = await client.request_json("GET", f"/executions/{execution_id}/raw")
    if not isinstance(raw, dict):
        raise BackendError(500, "INVALID_RESPONSE", "原始报文响应格式异常")
    turns = raw.get("turns") or []
    trace_expired = bool(raw.get("trace_expired"))
    target = next(
        (
            turn
            for turn in turns
            if isinstance(turn, dict) and int(turn.get("turn", -1)) == int(turn_index)
        ),
        None,
    )
    if target is None:
        available = [turn.get("turn") for turn in turns if isinstance(turn, dict)]
        raise BackendError(
            404,
            "TURN_NOT_FOUND",
            f"执行 {execution_id} 不存在第 {turn_index} 轮",
            hint=(
                "该执行的 Trace 文件已过保留期清理，仅剩 PG 热数据"
                if trace_expired
                else f"可用轮次：{available or '无'}"
            ),
        )
    if section == "request":
        payload: Any = target.get("request")
    elif section == "response":
        payload = target.get("response")
    else:
        payload = {
            "request": target.get("request"),
            "response": target.get("response"),
        }
    payload = mask_payload(payload, mask=mask_secrets)
    text = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
    safe_max = max(1, min(int(max_bytes), settings.mcp_raw_max_bytes))
    fragment, truncated = slice_utf8(text, int(offset), safe_max)
    total_bytes = len(text.encode("utf-8"))
    return McpToolResult(
        summary=(
            f"执行 {execution_id} 第 {turn_index} 轮 {section} 报文："
            f"读取 {len(fragment.encode('utf-8'))} / {total_bytes} 字节"
            + ("（已截断）" if truncated else "")
            + ("，敏感信息已掩码" if mask_secrets else "，明文返回")
            + ("；Trace 文件已过期，仅 PG 热数据" if trace_expired else "")
        ),
        data={
            "execution_id": execution_id,
            "turn_index": turn_index,
            "section": section,
            "offset": int(offset),
            "max_bytes": safe_max,
            "total_bytes": total_bytes,
            "trace_expired": trace_expired,
            "content": fragment,
        },
        truncated=truncated,
        web_url=trace_web_url(execution_id),
        hints=(
            ["继续读取请传入 offset=" + str(int(offset) + safe_max)]
            if truncated
            else []
        ),
    )


async def annotate_execution(
    client: InternalBackendClient,
    *,
    execution_id: int,
    manual_issue_type: str | None = None,
    manual_root_cause: str | None = None,
    manual_note: str | None = None,
) -> McpToolResult:
    payload = {
        "manual_issue_type": manual_issue_type,
        "manual_root_cause": manual_root_cause,
        "manual_note": manual_note,
    }
    data = await client.request_json(
        "PATCH", f"/executions/{execution_id}/annotation", json_body=payload
    )
    cleared = not any(
        value is not None
        for value in (manual_issue_type, manual_root_cause, manual_note)
    )
    return McpToolResult(
        summary=(
            f"已清除执行 {execution_id} 的人工标注"
            if cleared
            else f"已登记执行 {execution_id} 的失败根因：{manual_issue_type or '未分类'}"
        ),
        data={"execution": data},
        web_url=trace_web_url(execution_id),
    )


def _export_path(target: str, target_id: int) -> str:
    if target == "task_results":
        return f"/tasks/{target_id}/export"
    if target == "task_rounds":
        return f"/tasks/{target_id}/export/rounds"
    if target == "case_executions":
        return f"/cases/{target_id}/export/executions"
    raise ValueError(f"未知 target: {target}")


def _export_params(
    target: str,
    *,
    format: str,
    latest_per_case: bool,
    include_raw: bool,
    compress: str,
    verdict: str | None,
    include: str | None,
) -> dict[str, Any]:
    params: dict[str, Any] = {}
    if target == "task_results":
        params.update(
            {
                "format": format,
                "latest_per_case": latest_per_case,
                "include_raw": include_raw,
            }
        )
        if verdict:
            params["verdict"] = verdict
        if format == "jsonl":
            params.update({"compress": compress})
            if include:
                params["include"] = include
    elif target == "task_rounds":
        params.update({"format": format, "include_raw": include_raw})
    else:
        params.update({"format": format, "include_sandbox": False})
    return params


async def task_failure_summary(
    client: InternalBackendClient,
    *,
    task_id: int,
    latest_per_case: bool = True,
) -> McpToolResult:
    """轻量批次失败聚合：只查 PG 计数，不加载 Trace 原始报文。"""
    require(task_id, "task_id 不能为空")
    data = await client.request_json(
        "GET",
        f"/tasks/{task_id}/failure-summary",
        params={"latest_per_case": latest_per_case},
    )
    if not isinstance(data, dict):
        raise BackendError(500, "INVALID_RESPONSE", "失败聚合摘要响应格式异常")
    top = data.get("top_failed_cases") or []
    return McpToolResult(
        summary=(
            f"任务 {task_id} 共 {data.get('total', 0)} 次执行，"
            f"失败 {data.get('failed', 0)} 次，通过率 {data.get('pass_rate')}"
        ),
        data=data,
        web_url=web_url(f"/tasks/{task_id}"),
        hints=[
            "先看 status_counts / error_kind_counts 定位失败类型",
            "需要逐条明细时用 get_task_export_info 获取下载信息"
            "（默认 .jsonl；需要压缩请传 compress='gzip'）",
        ],
        resource_links=(
            [
                resource_ref(
                    f"agent-eval://tasks/{task_id}/failure-summary",
                    f"任务 {task_id} 失败聚合",
                )
            ]
            if top
            else []
        ),
    )


async def task_export_info(
    client: InternalBackendClient,
    *,
    task_id: int,
    format: Literal["jsonl", "xlsx"] = "jsonl",
    compress: Literal["none", "gzip"] = "none",
    verdict: str | None = None,
    include: str | None = None,
    latest_per_case: bool = True,
) -> McpToolResult:
    """返回带裁剪参数的导出下载信息（不拉取正文，适合先看 URL 再按需下载）。"""
    require(task_id, "task_id 不能为空")
    if compress == "gzip" and format != "jsonl":
        raise BackendError(422, "VALIDATION_ERROR", "仅 JSONL 支持 gzip 压缩")
    params = _export_params(
        "task_results",
        format=format,
        latest_per_case=latest_per_case,
        include_raw=False,
        compress=compress,
        verdict=verdict,
        include=include,
    )
    # R4-A08：先校验 task:export 与任务存在性/项目归属，再签发短时下载票据。
    await client.export_preflight("task_results", int(task_id))
    base = (settings.mcp_download_base_url or settings.report_base_url or "").strip().rstrip("/")
    if not base:
        raise BackendError(
            500,
            "REPORT_BASE_URL_MISSING",
            "未配置 REPORT_BASE_URL / MCP_DOWNLOAD_BASE_URL，无法生成下载链接",
            hint="请在 backend/.env 中配置 MCP_DOWNLOAD_BASE_URL 为后端可达地址",
        )
    ticket_payload = await client.download_ticket()
    ticket = str(ticket_payload.get("ticket") or "")
    query = urlencode(
        {**{key: str(value).lower() for key, value in params.items()}, "ticket": ticket}
    )
    url = f"{base}{settings.api_prefix}/tasks/{task_id}/export?{query}"
    suffix = (
        ".xlsx"
        if format == "xlsx"
        else (".jsonl.gz" if compress == "gzip" else ".jsonl")
    )
    return McpToolResult(
        # R2-A42：summary 只输出完整文件扩展名，避免 xlsx.xlsx / jsonl.jsonl.gz。
        summary=f"任务 {task_id} 导出信息已生成（{suffix}，60 秒内有效）",
        data={
            "format": format,
            "compress": compress,
            "verdict": verdict,
            "include": include,
            "expires_in": ticket_payload.get("expires_in"),
        },
        web_url=url,
        hints=["链接含 60 秒短时凭证；下载后可流式解析 JSONL", "先查失败聚合摘要再决定 verdict 过滤"],
    )


async def export_results(
    client: InternalBackendClient,
    *,
    target: str,
    target_id: int,
    format: str = "jsonl",
    latest_per_case: bool = True,
    include_raw: bool = False,
    compress: str = "none",
    verdict: str | None = None,
    include: str | None = None,
    max_bytes: int = 16384,
) -> McpToolResult:
    path = _export_path(target, target_id)
    require(target_id, "target_id 不能为空")
    params = _export_params(
        target,
        format=format,
        latest_per_case=latest_per_case,
        include_raw=include_raw,
        compress=compress,
        verdict=verdict,
        include=include,
    )

    if target == "task_results" and format == "jsonl" and compress == "gzip":
        # 压缩流不适合直接转文本返回，改为返回带裁剪参数的下载链接。
        return await task_export_info(
            client,
            task_id=target_id,
            format="jsonl",
            compress="gzip",
            verdict=verdict,
            include=include,
            latest_per_case=latest_per_case,
        )

    if format == "xlsx":
        # R4-A08：所有 target 的 xlsx 票据签发前统一做权限与存在性预检。
        await client.export_preflight(target, int(target_id))
        base = (
            settings.mcp_download_base_url or settings.report_base_url or ""
        ).strip().rstrip("/")
        if not base:
            raise BackendError(
                500,
                "REPORT_BASE_URL_MISSING",
                "未配置 REPORT_BASE_URL / MCP_DOWNLOAD_BASE_URL，无法生成可点击的 Excel 下载链接",
                hint="请在 backend/.env 中配置 MCP_DOWNLOAD_BASE_URL 为后端可达地址（如 http://<IP>:8000）",
            )
        ticket_payload = await client.download_ticket()
        ticket = str(ticket_payload.get("ticket") or "")
        query_parts = [f"{key}={str(value).lower()}" for key, value in params.items()]
        query_parts.append(f"ticket={ticket}")
        url = f"{base}{settings.api_prefix}{path}?{'&'.join(query_parts)}"
        return McpToolResult(
            summary=f"已生成 {target} Excel 报表下载链接（60 秒内有效）",
            data={"format": "xlsx", "expires_in": ticket_payload.get("expires_in")},
            web_url=url,
            hints=["链接含 60 秒短时凭证，请立即在浏览器打开下载"],
        )

    text = await client.request_text("GET", path, params=params)
    safe_max = max(1, min(int(max_bytes), settings.mcp_raw_max_bytes))
    fragment, truncated = truncate_utf8(text, safe_max)
    total_bytes = len(text.encode("utf-8"))
    lines = len(fragment.splitlines())
    return McpToolResult(
        summary=(
            f"已返回 {target}#{target_id} 的 JSONL 片段：{lines} 行 / "
            f"{total_bytes} 字节"
            + ("（已截断）" if truncated else "")
        ),
        data={
            "format": "jsonl",
            "target": target,
            "target_id": target_id,
            "total_bytes": total_bytes,
            "content": fragment,
        },
        truncated=truncated,
        web_url=web_url(f"/tasks/{target_id}" if target.startswith("task") else f"/cases/{target_id}"),
        hints=(
            ["内容较大，可改用 format=\"xlsx\" 获取完整报表下载链接"]
            if truncated
            else []
        ),
    )


def register(mcp: FastMCP, client: InternalBackendClient) -> None:
    @mcp.tool(
        name="refresh_execution_telemetry",
        title="重拉外部调用链",
        annotations=ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=False,
            openWorldHint=True,
        ),
    )
    async def refresh_execution_telemetry(
        execution_id: int,
        project_id: int | None = None,
        project_code: str | None = None,
    ) -> McpToolResult:
        """触发执行记录的外部 Trace 异步回填重拉（复用 control_store 冷却限流）。"""

        async def _run() -> McpToolResult:
            async with project_scope(project_id, project_code):
                data = await client.request_json(
                    "POST", f"/executions/{execution_id}/telemetry/refresh"
                )
                return McpToolResult(
                    summary=f"已触发执行 #{execution_id} 的外部调用链重拉",
                    data=data,
                    web_url=trace_web_url(execution_id),
                )

        return await guarded(_run, summary="重拉外部调用链")

    @mcp.tool(name="list_executions", title="查询执行记录列表", annotations=_READ)
    async def list_executions_tool(
        task_id: int | None = None,
        case_id: int | None = None,
        status: str | None = None,
        source: str | None = None,
        pass_flag: bool | None = None,
        hours: int | None = None,
        page: int = 1,
        page_size: int = 20,
        compact: bool = False,
        project_id: int | None = None,
        project_code: str | None = None,
    ) -> McpToolResult:
        """返回执行列表；compact=True 仅保留移动端关键指标。"""
        async def _run() -> McpToolResult:
            async with project_scope(project_id, project_code):
                return await list_executions(
                    client,
                    task_id=task_id,
                    case_id=case_id,
                    status=status,
                    source=source,
                    pass_flag=pass_flag,
                    hours=hours,
                    page=page,
                    page_size=page_size,
                    compact=compact,
                )

        return await guarded(_run, summary="查询执行记录")

    @mcp.tool(
        name="get_execution_trace", title="查看单笔全链路 Trace", annotations=_READ
    )
    async def get_execution_trace(
        execution_id: int,
        include_snapshot: bool = False,
        include_judge_prompts: bool = False,
        compact: bool = False,
        project_id: int | None = None,
        project_code: str | None = None,
    ) -> McpToolResult:
        """返回逐轮对话、工具调用 SQL、规则校验、事实判分、多裁判与人工标注。"""
        async def _run() -> McpToolResult:
            async with project_scope(project_id, project_code):
                return await execution_trace(
                    client,
                    execution_id=execution_id,
                    include_snapshot=include_snapshot,
                    include_judge_prompts=include_judge_prompts,
                    compact=compact,
                )

        return await guarded(_run, summary="获取执行 Trace")

    @mcp.tool(
        name="get_execution_raw_excerpt",
        title="分页读取原始请求/响应报文",
        annotations=_READ,
    )
    async def get_execution_raw_excerpt(
        execution_id: int,
        turn_index: int = 1,
        section: Literal["request", "response", "both"] = "both",
        offset: int = 0,
        max_bytes: int = 16384,
        mask_secrets: bool = True,
        confirm_token: str | None = None,
        project_id: int | None = None,
        project_code: str | None = None,
    ) -> McpToolResult:
        """默认掩码敏感头，UTF-8 安全截断并标注 truncated。

        ``mask_secrets=False``（关闭脱敏）为两阶段确认：首次调用只返回风险提示与
        ``confirm_token``，需在 120 秒内携带相同参数与 ``confirm_token`` 再次调用才返回明文。
        """

        async def _run() -> McpToolResult:
            async with project_scope(project_id, project_code):
                return await raw_excerpt(
                    client,
                    execution_id=execution_id,
                    turn_index=turn_index,
                    section=section,
                    offset=offset,
                    max_bytes=max_bytes,
                    mask_secrets=mask_secrets,
                    confirm_token=confirm_token,
                )

        return await guarded(_run, summary="读取原始报文")

    @mcp.tool(
        name="annotate_execution", title="标注或清除失败根因", annotations=_ANNOTATE
    )
    async def annotate_execution_tool(
        execution_id: int,
        manual_issue_type: Literal[
            "CASE", "SYSTEM", "ENVIRONMENT", "DATA", "PROMPT", "UNKNOWN"
        ]
        | None = None,
        manual_root_cause: str | None = None,
        manual_note: str | None = None,
        project_id: int | None = None,
        project_code: str | None = None,
    ) -> McpToolResult:
        """登记问题归属/根因/说明，三项全空清除标注。"""

        async def _run() -> McpToolResult:
            async with project_scope(project_id, project_code):
                return await annotate_execution(
                    client,
                    execution_id=execution_id,
                    manual_issue_type=manual_issue_type,
                    manual_root_cause=manual_root_cause,
                    manual_note=manual_note,
                )

        return await guarded(_run, summary="标注执行结果")

    @mcp.tool(name="export_results", title="导出任务或用例执行报表", annotations=_EXPORT)
    async def export_results_tool(
        target: Literal["task_results", "task_rounds", "case_executions"],
        target_id: int,
        format: Literal["jsonl", "xlsx"] = "jsonl",
        latest_per_case: bool = True,
        include_raw: bool = False,
        compress: Literal["none", "gzip"] = "none",
        verdict: str | None = None,
        include: str | None = None,
        max_bytes: int = 16384,
        project_id: int | None = None,
        project_code: str | None = None,
    ) -> McpToolResult:
        """jsonl 直接返回截断内容；xlsx 返回 60 秒可直点下载链接。"""

        async def _run() -> McpToolResult:
            async with project_scope(project_id, project_code):
                return await export_results(
                    client,
                    target=target,
                    target_id=target_id,
                    format=format,
                    latest_per_case=latest_per_case,
                    include_raw=include_raw,
                    compress=compress,
                    verdict=verdict,
                    include=include,
                    max_bytes=max_bytes,
                )

        return await guarded(_run, summary="导出报表")

    @mcp.tool(
        name="get_task_failure_summary",
        title="批次失败聚合摘要",
        annotations=_READ,
    )
    async def get_task_failure_summary_tool(
        task_id: int,
        latest_per_case: bool = True,
        project_id: int | None = None,
        project_code: str | None = None,
    ) -> McpToolResult:
        """只返回状态/根因计数与 Top 失败用例，不加载 Trace 原文。"""

        async def _run() -> McpToolResult:
            async with project_scope(project_id, project_code):
                return await task_failure_summary(
                    client,
                    task_id=task_id,
                    latest_per_case=latest_per_case,
                )

        return await guarded(_run, summary="获取批次失败聚合")

    @mcp.tool(
        name="get_task_export_info",
        title="获取批次导出下载信息",
        annotations=_EXPORT,
    )
    async def get_task_export_info_tool(
        task_id: int,
        format: Literal["jsonl", "xlsx"] = "jsonl",
        compress: Literal["none", "gzip"] = "none",
        verdict: str | None = None,
        include: str | None = None,
        latest_per_case: bool = True,
        project_id: int | None = None,
        project_code: str | None = None,
    ) -> McpToolResult:
        """返回带 verdict/include/compress 的 60 秒下载链接，不拉取正文。"""

        async def _run() -> McpToolResult:
            async with project_scope(project_id, project_code):
                return await task_export_info(
                    client,
                    task_id=task_id,
                    format=format,
                    compress=compress,
                    verdict=verdict,
                    include=include,
                    latest_per_case=latest_per_case,
                )

        return await guarded(_run, summary="获取导出下载信息")
