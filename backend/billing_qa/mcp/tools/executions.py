"""域 4：全链路 Trace、原始报文、标注与结果导出（5 个工具）。"""

from __future__ import annotations

import json
from typing import Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from billing_qa.core.config import settings
from billing_qa.mcp.client import BackendError, InternalBackendClient
from billing_qa.mcp.formatter import (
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
from billing_qa.mcp.schemas import McpToolResult
from billing_qa.mcp.tools import guarded, page_params, require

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
    return McpToolResult(
        summary=f"共 {total} 条执行记录，本页 {len(items)} 条",
        data={"items": items},
        pagination=pagination(safe_page, safe_size, total),
        web_url=web_url("/trace"),
        hints=["用 get_execution_trace 查看单笔全链路，用 get_execution_raw_excerpt 读原始报文"],
    )


async def execution_trace(
    client: InternalBackendClient,
    *,
    execution_id: int,
    include_snapshot: bool = False,
    include_judge_prompts: bool = False,
) -> McpToolResult:
    detail = await client.request_json("GET", f"/executions/{execution_id}")
    if not isinstance(detail, dict):
        raise BackendError(500, "INVALID_RESPONSE", "执行详情响应格式异常")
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
                f"billing-qa://executions/{execution_id}/trace",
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
) -> McpToolResult:
    raw = await client.request_json("GET", f"/executions/{execution_id}/raw")
    if not isinstance(raw, dict):
        raise BackendError(500, "INVALID_RESPONSE", "原始报文响应格式异常")
    turns = raw.get("turns") or []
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
            hint=f"可用轮次：{available or '无'}",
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
        ),
        data={
            "execution_id": execution_id,
            "turn_index": turn_index,
            "section": section,
            "offset": int(offset),
            "max_bytes": safe_max,
            "total_bytes": total_bytes,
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


async def export_results(
    client: InternalBackendClient,
    *,
    target: str,
    target_id: int,
    format: str = "jsonl",
    latest_per_case: bool = True,
    include_raw: bool = False,
    max_bytes: int = 16384,
) -> McpToolResult:
    path = _export_path(target, target_id)
    require(target_id, "target_id 不能为空")
    params: dict[str, Any] = {}
    if target == "task_results":
        params.update(
            {
                "format": format,
                "latest_per_case": latest_per_case,
                "include_raw": include_raw,
            }
        )
    elif target == "task_rounds":
        params.update({"format": format, "include_raw": include_raw})
    else:
        params.update({"format": format, "include_sandbox": False})

    if format == "xlsx":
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
    ) -> McpToolResult:
        """返回紧凑执行列表。"""
        return await guarded(
            lambda: list_executions(
                client,
                task_id=task_id,
                case_id=case_id,
                status=status,
                source=source,
                pass_flag=pass_flag,
                hours=hours,
                page=page,
                page_size=page_size,
            ),
            summary="查询执行记录",
        )

    @mcp.tool(
        name="get_execution_trace", title="查看单笔全链路 Trace", annotations=_READ
    )
    async def get_execution_trace(
        execution_id: int,
        include_snapshot: bool = False,
        include_judge_prompts: bool = False,
    ) -> McpToolResult:
        """返回逐轮对话、工具调用 SQL、规则校验、事实判分、多裁判与人工标注。"""
        return await guarded(
            lambda: execution_trace(
                client,
                execution_id=execution_id,
                include_snapshot=include_snapshot,
                include_judge_prompts=include_judge_prompts,
            ),
            summary="获取执行 Trace",
        )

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
    ) -> McpToolResult:
        """默认掩码敏感头，UTF-8 安全截断并标注 truncated。"""
        return await guarded(
            lambda: raw_excerpt(
                client,
                execution_id=execution_id,
                turn_index=turn_index,
                section=section,
                offset=offset,
                max_bytes=max_bytes,
                mask_secrets=mask_secrets,
            ),
            summary="读取原始报文",
        )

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
    ) -> McpToolResult:
        """登记问题归属/根因/说明，三项全空清除标注。"""
        return await guarded(
            lambda: annotate_execution(
                client,
                execution_id=execution_id,
                manual_issue_type=manual_issue_type,
                manual_root_cause=manual_root_cause,
                manual_note=manual_note,
            ),
            summary="标注执行结果",
        )

    @mcp.tool(name="export_results", title="导出任务或用例执行报表", annotations=_EXPORT)
    async def export_results_tool(
        target: Literal["task_results", "task_rounds", "case_executions"],
        target_id: int,
        format: Literal["jsonl", "xlsx"] = "jsonl",
        latest_per_case: bool = True,
        include_raw: bool = False,
        max_bytes: int = 16384,
    ) -> McpToolResult:
        """jsonl 直接返回截断内容；xlsx 返回 60 秒可直点下载链接。"""
        return await guarded(
            lambda: export_results(
                client,
                target=target,
                target_id=target_id,
                format=format,
                latest_per_case=latest_per_case,
                include_raw=include_raw,
                max_bytes=max_bytes,
            ),
            summary="导出报表",
        )
