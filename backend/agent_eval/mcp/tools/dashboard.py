"""域 1：大盘观测、个人上下文与通知（ARCH-007 增强）。"""

from __future__ import annotations

import asyncio
from typing import Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from agent_eval.mcp.client import BackendError, InternalBackendClient
from agent_eval.mcp.confirm import ensure_confirmed
from agent_eval.mcp.formatter import (
    pagination,
    resource_ref,
    web_url,
)
from agent_eval.mcp.schemas import McpToolResult
from agent_eval.mcp.tools import (
    _NOTIFICATION_READ_ACTIONS,
    _NOTIFICATION_WRITE_ACTIONS,
    guarded,
    project_scope,
    require,
)

_READ = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)
_MANAGE = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=True,
    idempotentHint=False,
    openWorldHint=False,
)


def _compact_notification(item: dict[str, Any]) -> dict[str, Any]:
    hint = item.get("agent_hint") if isinstance(item.get("agent_hint"), dict) else {}
    return {
        "id": item.get("id"),
        "title": item.get("title"),
        "level": item.get("level"),
        "event_type": item.get("event_type"),
        "project_code": item.get("project_code"),
        "resource": item.get("resource_type"),
        "resource_id": item.get("resource_id"),
        "read_at": item.get("read_at"),
        "created_at": item.get("created_at"),
        "agent_hint": {
            "project_id": hint.get("project_id"),
            "resource_type": hint.get("resource_type"),
            "resource_id": hint.get("resource_id"),
            "suggested_tools": hint.get("suggested_tools"),
            "suggested_prompt": hint.get("suggested_prompt"),
        },
    }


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
            resource_ref("agent-eval://overview/dashboard", "质量大盘总览")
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


async def get_my_context(client: InternalBackendClient) -> McpToolResult:
    """当前身份、令牌作用域与可切换项目清单（外部 Agent 连接后的第一步）。"""
    from agent_eval.core.context import (
        mcp_allowed_projects_var,
        mcp_connection_project_var,
        mcp_scopes_var,
        mcp_token_id_var,
        mcp_token_scope_type_var,
    )
    from agent_eval.mcp.project_echo import project_echo

    me, workspaces = await asyncio.gather(
        client.request_json("GET", "/auth/me"),
        client.request_json("GET", "/workspaces/my"),
    )
    projects: list[dict[str, Any]] = []
    if isinstance(workspaces, dict):
        for domain_entry in workspaces.get("domains") or []:
            if not isinstance(domain_entry, dict):
                continue
            # ``GET /workspaces/my`` 返回 ``{"domain": {...}, "projects": [...]}``
            # 包装结构；同时兼容历史 / 测试夹具中的扁平 ``{"id", "code", "projects"}``。
            wrapped = domain_entry.get("domain")
            domain_info = wrapped if isinstance(wrapped, dict) else domain_entry
            domain_id = domain_info.get("id")
            domain_code = domain_info.get("code")
            for project in domain_entry.get("projects") or []:
                if not isinstance(project, dict):
                    continue
                projects.append(
                    {
                        "id": project.get("id"),
                        "code": project.get("code"),
                        "name": project.get("name"),
                        "stage": project.get("stage"),
                        "domain_id": (
                            domain_id
                            if domain_id is not None
                            else project.get("domain_id")
                        ),
                        "domain_code": domain_code,
                        "role": project.get("role"),
                    }
                )
    scope_type = (mcp_token_scope_type_var.get() or "").upper()
    connection_bound = mcp_connection_project_var.get()
    connection_locked = scope_type in ("PROJECT", "USER") and connection_bound is not None
    allowed_projects = mcp_allowed_projects_var.get()
    if connection_locked:
        project_hint = (
            "当前连接已绑定单个项目，所有项目级工具均在该项目内执行，"
            "不能通过 project_id / project_code 参数切换到其他项目"
        )
    elif scope_type == "USER":
        project_hint = (
            "当前连接未绑定项目：调用项目级工具必须显式传入 project_id / project_code，"
            "且仅限令牌白名单内的项目；建议改用单项目令牌或在连接头配置 X-Project-Id"
        )
    else:
        project_hint = (
            "调用项目级工具必须显式传入 project_id / project_code（或在连接头绑定项目）；"
            "可先用本工具返回的项目清单选择目标项目"
        )
    return McpToolResult(
        summary=(
            f"当前身份 {me.get('username') if isinstance(me, dict) else ''}，"
            f"可切换 {len(projects)} 个项目"
        ),
        data={
            "user": me,
            "token": {
                "scope_type": mcp_token_scope_type_var.get(),
                "token_id": mcp_token_id_var.get(),
                "scopes": sorted(mcp_scopes_var.get() or []),
                # 兼容字段：等价于 connection_bound_project_id
                "bound_project_id": connection_bound,
                "connection_bound_project_id": connection_bound,
                "connection_locked": connection_locked,
                "allowed_project_ids": (
                    sorted(allowed_projects) if allowed_projects is not None else None
                ),
            },
            "effective_project": await project_echo(connection_bound),
            "projects": projects,
        },
        resource_links=[
            resource_ref("agent-eval://me/projects", "我的项目清单"),
            resource_ref("agent-eval://me/inbox", "我的通知收件箱"),
        ],
        hints=[project_hint],
    )


def _require_notification_scope(action: str) -> None:
    """工具入口按动作校验 PAT scopes（P2-01）；开发兼容模式（无 scopes）放行。"""
    from agent_eval.core.context import mcp_scopes_var

    scopes = mcp_scopes_var.get()
    if scopes is None:
        return
    if action in _NOTIFICATION_READ_ACTIONS:
        required = "notification:read"
    elif action in _NOTIFICATION_WRITE_ACTIONS:
        required = "notification:subscribe_self"
    else:
        return
    if required in scopes:
        return
    if any(scope.endswith(":*") and required.startswith(scope[:-1]) for scope in scopes):
        return
    raise BackendError(
        403,
        "MCP_SCOPE_FORBIDDEN",
        f"当前令牌缺少 {required} scope，无法执行 manage_notifications({action})",
        hint="请使用具备对应通知权限的个人访问令牌",
    )


async def manage_notifications_impl(
    client: InternalBackendClient,
    *,
    action: str,
    delivery_id: int | None = None,
    channel_id: int | None = None,
    payload: dict[str, Any] | None = None,
    project_id: int | None = None,
    category: str | None = None,
    unread_only: bool = False,
    since_id: int | None = None,
    limit: int = 20,
    compact: bool = False,
    confirm_token: str | None = None,
) -> McpToolResult:
    safe_limit = max(1, min(int(limit), 50))
    _require_notification_scope(action)
    if action == "inbox":
        data = await client.request_json(
            "GET",
            "/notifications",
            params={
                "project_id": project_id,
                "category": category,
                "unread_only": unread_only,
                "since_id": since_id,
                "limit": safe_limit,
            },
        )
        items = data.get("items", []) if isinstance(data, dict) else []
        if compact:
            items = [_compact_notification(item) for item in items]
        return McpToolResult(
            summary=f"当前返回 {len(items)} 条通知，未读 {data.get('unread_count', 0) if isinstance(data, dict) else 0} 条",
            data={
                "items": items,
                "unread_count": data.get("unread_count", 0) if isinstance(data, dict) else 0,
                "since_id": since_id,
            },
            web_url=web_url("/me"),
        )
    if action == "mark_read":
        did = int(require(delivery_id, "需要 delivery_id"))
        data = await client.request_json("POST", f"/notifications/{did}/read")
        return McpToolResult(summary=f"已标记通知 #{did} 已读", data=data)
    if action == "mark_all_read":
        data = await client.request_json("POST", "/notifications/read-all")
        return McpToolResult(summary="已全部标记已读", data=data)
    if action == "catalog":
        data = await client.request_json("GET", "/notifications/catalog")
        return McpToolResult(
            summary="已返回通知事件目录、通道类型与条件规则 Schema",
            data=data,
            web_url=web_url("/me"),
        )
    if action == "get_preferences":
        data = await client.request_json("GET", "/notifications/preferences")
        return McpToolResult(summary="已返回本人通知总开关", data=data)
    if action == "update_preferences":
        data = await client.request_json(
            "PUT", "/notifications/preferences", json_body=dict(payload or {})
        )
        return McpToolResult(summary="已更新本人通知总开关", data=data)
    if action == "list_channels":
        data = await client.request_json("GET", "/notifications/channels")
        return McpToolResult(
            summary=f"返回 {len(data) if isinstance(data, list) else 0} 个外部接收通道",
            data={"items": data if isinstance(data, list) else []},
        )
    if action == "get_matrix":
        data = await client.request_json("GET", "/notifications/subscriptions")
        return McpToolResult(
            summary=f"返回 {len(data) if isinstance(data, list) else 0} 条订阅矩阵单元格",
            data={"items": data if isinstance(data, list) else []},
        )
    if action == "upsert_matrix":
        data = await client.request_json(
            "PUT",
            "/notifications/subscriptions/matrix",
            json_body=dict(payload or {}),
        )
        return McpToolResult(
            summary="已保存本人订阅矩阵",
            data={"items": data if isinstance(data, list) else []},
        )
    if action == "create_channel":
        body = dict(require(payload, "create_channel 需要 payload（name/channel_type/config）"))
        data = await client.request_json(
            "POST", "/notifications/channels", json_body=body
        )
        return McpToolResult(
            summary=f"已创建外部通道：{body.get('name') or data.get('name')}",
            data=data,
            web_url=web_url("/me"),
        )
    if action == "update_channel":
        cid = int(require(channel_id, "需要 channel_id"))
        body = dict(require(payload, "update_channel 需要 payload"))
        data = await client.request_json(
            "PATCH", f"/notifications/channels/{cid}", json_body=body
        )
        return McpToolResult(summary=f"已更新外部通道 #{cid}", data=data)
    if action == "delete_channel":
        cid = int(require(channel_id, "delete_channel 需要 channel_id"))

        async def _channel_preview() -> Any:
            rows = await client.request_json("GET", "/notifications/channels")
            items = rows if isinstance(rows, list) else []
            found = next(
                (
                    item
                    for item in items
                    if isinstance(item, dict) and int(item.get("id") or 0) == cid
                ),
                None,
            )
            return {"channel_id": cid, "channel": found}

        # AUDIT-057：删除通道不可撤销，必须两阶段确认。
        pending = await ensure_confirmed(
            tool_name="manage_notifications",
            action=action,
            params={"channel_id": cid},
            confirm_token=confirm_token,
            preview_factory=_channel_preview,
            summary=f"删除外部接收通道 #{cid}（不可撤销）",
            web_url=web_url("/me"),
        )
        if pending is not None:
            return pending
        await client.request_json("DELETE", f"/notifications/channels/{cid}")
        return McpToolResult(summary=f"已删除外部通道 #{cid}", data={"deleted": True})
    if action == "test_channel":
        cid = int(require(channel_id, "需要 channel_id"))
        data = await client.request_json(
            "POST", f"/notifications/channels/{cid}/test"
        )
        return McpToolResult(summary=f"已测试外部通道 #{cid}", data=data)
    raise ValueError(f"未知的 manage_notifications action: {action}")


async def notifications(
    client: InternalBackendClient,
    *,
    limit: int = 20,
    project_id: int | None = None,
    category: str | None = None,
    unread_only: bool = False,
    since_id: int | None = None,
    compact: bool = False,
) -> McpToolResult:
    return await manage_notifications_impl(
        client,
        action="inbox",
        project_id=project_id,
        category=category,
        unread_only=unread_only,
        since_id=since_id,
        limit=limit,
        compact=compact,
    )


NotificationsAction = Literal[
    "inbox",
    "mark_read",
    "mark_all_read",
    "catalog",
    "get_preferences",
    "update_preferences",
    "list_channels",
    "get_matrix",
    "upsert_matrix",
    "create_channel",
    "update_channel",
    "delete_channel",
    "test_channel",
]


def register(mcp: FastMCP, client: InternalBackendClient) -> None:
    @mcp.tool(
        name="get_dashboard_overview",
        title="质量大盘总览",
        annotations=_READ,
    )
    async def get_dashboard_overview(
        hours: int = 24,
        days: int = 7,
        all_time: bool = False,
        project_id: int | None = None,
        project_code: str | None = None,
    ) -> McpToolResult:
        """一键汇总执行通过率、趋势、契约事实与数据集分布。"""
        async def _run() -> McpToolResult:
            async with project_scope(project_id, project_code):
                return await dashboard_overview(
                    client, hours=hours, days=days, all_time=all_time
                )

        return await guarded(_run, summary="获取质量大盘")

    @mcp.tool(
        name="compare_environments",
        title="跨环境质量对比",
        annotations=_READ,
    )
    async def compare_environments(
        days: int = 7,
        project_id: int | None = None,
        project_code: str | None = None,
    ) -> McpToolResult:
        """按执行环境横向对比通过率、TTFT、P95 与 Token 消耗。"""
        async def _run() -> McpToolResult:
            async with project_scope(project_id, project_code):
                return await environment_comparison(client, days=days)

        return await guarded(_run, summary="获取跨环境对比")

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
        project_id: int | None = None,
        project_code: str | None = None,
    ) -> McpToolResult:
        """展示通过率最低的前 limit 条契约事实及总数。"""
        async def _run() -> McpToolResult:
            async with project_scope(project_id, project_code):
                return await fact_stats(
                    client,
                    case_id=case_id,
                    since=since,
                    until=until,
                    all_time=all_time,
                    limit=limit,
                )

        return await guarded(_run, summary="获取事实级统计")

    @mcp.tool(
        name="get_my_context",
        title="我的身份与可切换项目",
        annotations=_READ,
    )
    async def get_my_context_tool() -> McpToolResult:
        """返回当前用户、令牌类型 / scopes 与可切换项目清单（只读自检）。"""
        return await guarded(lambda: get_my_context(client), summary="获取个人上下文")

    @mcp.tool(
        name="manage_notifications",
        title="个人通知与订阅管理",
        annotations=_MANAGE,
    )
    async def manage_notifications(
        action: NotificationsAction,
        delivery_id: int | None = None,
        channel_id: int | None = None,
        payload: dict[str, Any] | None = None,
        project_id: int | None = None,
        project_code: str | None = None,
        category: str | None = None,
        unread_only: bool = False,
        since_id: int | None = None,
        limit: int = 20,
        compact: bool = False,
        confirm_token: str | None = None,
    ) -> McpToolResult:
        """收件箱、已读回执、目录、总开关、外部通道与订阅矩阵。

        参数语义（MCP-10）：``project_id`` / ``project_code`` 是**作用域参数**，决定本次
        请求的项目上下文；其中 ``project_id`` 在 ``inbox`` 动作下同时作为**过滤条件**
        （只返回该项目的通知）。连接已绑定项目时，``project_id`` 必须与绑定项目一致。

        本工具属于用户级自服务（按用户隔离，不依赖项目上下文）：未绑定连接项目的多项目令牌
        **无需传项目**即可调用，此时收件箱返回本人全部有权项目的通知。
        """

        async def _run() -> McpToolResult:
            async with project_scope(project_id, project_code, project_required=False):
                return await manage_notifications_impl(
                    client,
                    action=action,
                    delivery_id=delivery_id,
                    channel_id=channel_id,
                    payload=payload,
                    project_id=project_id,
                    category=category,
                    unread_only=unread_only,
                    since_id=since_id,
                    limit=limit,
                    compact=compact,
                    confirm_token=confirm_token,
                )

        return await guarded(_run, summary="个人通知管理")

    @mcp.tool(
        name="list_notifications",
        title="查看系统通知",
        annotations=_READ,
    )
    async def list_notifications(
        limit: int = 20,
        project_id: int | None = None,
        project_code: str | None = None,
        category: str | None = None,
        unread_only: bool = False,
        since_id: int | None = None,
        compact: bool = False,
    ) -> McpToolResult:
        """查看平台统一告警、任务终态与流转通知。

        ``project_id`` / ``project_code`` 是作用域参数；``project_id`` 同时作为收件箱过滤条件。
        连接已绑定项目时，``project_id`` 必须与绑定项目一致。本工具属于用户级自服务：
        未绑定连接项目的多项目令牌无需传项目即可调用。
        """

        async def _run() -> McpToolResult:
            async with project_scope(project_id, project_code, project_required=False):
                return await notifications(
                    client,
                    limit=limit,
                    project_id=project_id,
                    category=category,
                    unread_only=unread_only,
                    since_id=since_id,
                    compact=compact,
                )

        return await guarded(_run, summary="获取系统通知")


__all__ = [
    "dashboard_overview",
    "environment_comparison",
    "fact_stats",
    "get_my_context",
    "manage_notifications_impl",
    "notifications",
    "register",
]
