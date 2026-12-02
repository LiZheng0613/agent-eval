"""域 1：大盘观测、统计与通知（4 个工具）。"""

from __future__ import annotations

import asyncio

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from billing_qa.mcp.client import InternalBackendClient
from billing_qa.mcp.formatter import (
    pagination,
    resource_ref,
    web_url,
)
from billing_qa.mcp.schemas import McpToolResult
from billing_qa.mcp.tools import guarded

_READ = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)


async def dashboard_overview(
    client: InternalBackendClient,
    *,
    hours: int = 24,
    days: int = 7,
    all_time: bool = False,
) -> McpToolResult:
    safe_hours = max(1, min(int(hours), 24 * 30))
    safe_days = max(1, min(int(days), 30))
    summary, pass_rate, stats, datasets = await asyncio.gather(
        client.request_json(
            "GET", "/executions/summary", params={"hours": safe_hours, "days": safe_days}
        ),
        client.request_json(
            "GET", "/executions/pass-rate", params={"hours": safe_hours}
        ),
        client.request_json(
            "GET", "/stats/overview", params={"all_time": all_time}
        ),
        client.request_json("GET", "/stats/datasets"),
    )
    rate = (
        pass_rate.get("pass_rate") if isinstance(pass_rate, dict) else None
    )
    execution_total = (
        stats.get("execution_total") if isinstance(stats, dict) else None
    )
    summary_text = (
        f"近 {safe_hours} 小时执行 {rate if rate is not None else '暂无'}% 通过"
        f"（契约执行总数 {execution_total if execution_total is not None else 0}）"
    )
    return McpToolResult(
        summary=summary_text,
        data={
            "execution_summary": summary,
            "pass_rate": pass_rate,
            "stats_overview": stats,
            "datasets": datasets,
        },
        web_url=web_url("/"),
        resource_links=[
            resource_ref("billing-qa://overview/dashboard", "质量大盘总览")
        ],
        hints=[
            "需要定位下降原因时，继续调用 compare_environments 或 get_fact_stats",
        ],
    )


async def environment_comparison(
    client: InternalBackendClient, *, days: int = 7
) -> McpToolResult:
    safe_days = max(1, min(int(days), 30))
    data = await client.request_json(
        "GET", "/executions/environment-summary", params={"days": safe_days}
    )
    rows = data if isinstance(data, list) else (data or {}).get("environments", [])
    return McpToolResult(
        summary=f"已返回近 {safe_days} 天 {len(rows)} 个执行环境的质量对比",
        data={"days": safe_days, "environments": rows},
        web_url=web_url("/"),
        hints=["重点关注通过率骤降或 P95 明显升高的环境"],
    )


async def fact_stats(
    client: InternalBackendClient,
    *,
    case_id: int | None = None,
    since: str | None = None,
    until: str | None = None,
    all_time: bool = False,
    limit: int = 30,
) -> McpToolResult:
    safe_limit = max(1, min(int(limit), 200))
    items = await client.request_json(
        "GET",
        "/stats/facts",
        params={
            "case_id": case_id,
            "since": since,
            "until": until,
            "all_time": all_time,
        },
    )
    rows = items if isinstance(items, list) else []
    top = rows[:safe_limit]
    lowest = top[0] if top else None
    summary_text = f"共 {len(rows)} 条契约事实"
    if lowest:
        summary_text += (
            f"，最低通过率 {lowest.get('pass_rate')}%"
            f"（{lowest.get('label') or lowest.get('fact_id')}）"
        )
    return McpToolResult(
        summary=summary_text,
        data={"items": top, "total_facts": len(rows)},
        pagination=pagination(1, safe_limit, len(rows)) if len(rows) > safe_limit else None,
        web_url=web_url("/ops"),
        hints=[
            "通过率最低的事实通常对应口径或 Prompt 缺口，可结合 manage_caliber 查看口径定义",
        ],
    )


async def notifications(
    client: InternalBackendClient, *, limit: int = 20
) -> McpToolResult:
    # 后端 /notifications 的 limit 上限为 20，这里做收敛避免 422。
    safe_limit = max(1, min(int(limit), 20))
    items = await client.request_json(
        "GET", "/notifications", params={"limit": safe_limit}
    )
    rows = items if isinstance(items, list) else []
    return McpToolResult(
        summary=f"当前共返回 {len(rows)} 条系统通知",
        data={"items": rows},
        web_url=web_url("/"),
        hints=["通知含任务熔断、环境探活失败等告警，建议优先处理高等级项"],
    )


def register(mcp: FastMCP, client: InternalBackendClient) -> None:
    @mcp.tool(
        name="get_dashboard_overview",
        title="质量大盘总览",
        annotations=_READ,
    )
    async def get_dashboard_overview(
        hours: int = 24, days: int = 7, all_time: bool = False
    ) -> McpToolResult:
        """一键汇总执行通过率、趋势、契约事实与数据集分布。"""
        return await guarded(
            lambda: dashboard_overview(
                client, hours=hours, days=days, all_time=all_time
            ),
            summary="获取质量大盘",
        )

    @mcp.tool(
        name="compare_environments",
        title="跨环境质量对比",
        annotations=_READ,
    )
    async def compare_environments(days: int = 7) -> McpToolResult:
        """按执行环境横向对比通过率、TTFT、P95 与 Token 消耗。"""
        return await guarded(
            lambda: environment_comparison(client, days=days),
            summary="获取跨环境对比",
        )

    @mcp.tool(
        name="get_fact_stats",
        title="事实级通过率统计",
        annotations=_READ,
    )
    async def get_fact_stats(
        case_id: int | None = None,
        since: str | None = None,
        until: str | None = None,
        all_time: bool = False,
        limit: int = 30,
    ) -> McpToolResult:
        """展示通过率最低的前 limit 条契约事实及总数。"""
        return await guarded(
            lambda: fact_stats(
                client,
                case_id=case_id,
                since=since,
                until=until,
                all_time=all_time,
                limit=limit,
            ),
            summary="获取事实级统计",
        )

    @mcp.tool(
        name="list_notifications",
        title="查看系统通知",
        annotations=_READ,
    )
    async def list_notifications(limit: int = 20) -> McpToolResult:
        """查看平台统一告警与状态通知。"""
        return await guarded(
            lambda: notifications(client, limit=limit),
            summary="获取系统通知",
        )
