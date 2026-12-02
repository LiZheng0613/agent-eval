"""域 7：数据治理与用户/角色/审计管理（2 个工具）。"""

from __future__ import annotations

from typing import Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from billing_qa.mcp.client import InternalBackendClient
from billing_qa.mcp.formatter import pagination, web_url
from billing_qa.mcp.schemas import McpToolResult
from billing_qa.mcp.tools import guarded, page_params, require

_DESTRUCTIVE = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=True,
    idempotentHint=False,
    openWorldHint=True,
)

_USER_FILTERS = ("keyword", "status", "role_id")
_AUDIT_FILTERS = (
    "actor_id",
    "action",
    "resource",
    "success",
    "date_from",
    "date_to",
)


async def manage_maintenance(
    client: InternalBackendClient,
    *,
    action: str,
    payload: dict[str, Any] | None = None,
) -> McpToolResult:
    if action == "get_retention":
        data = await client.request_json("GET", "/maintenance/retention")
        return McpToolResult(
            summary="已返回当前数据保留策略",
            data={"retention": data},
            web_url=web_url("/settings"),
        )
    if action == "preview_cleanup":
        data = await client.request_json("POST", "/maintenance/cleanup/preview")
        return McpToolResult(
            summary="已生成待清理数据预览（未执行删除）",
            data={"preview": data},
            web_url=web_url("/settings"),
            hints=["确认预览规模后，再调用 run_cleanup 执行清理"],
        )
    if action == "run_cleanup":
        data = await client.request_json(
            "POST", "/maintenance/cleanup/run", json_body=payload or {}
        )
        dry_run = bool(
            (data or {}).get("dry_run", (payload or {}).get("dry_run", False))
        )
        return McpToolResult(
            summary=("数据清理预演完成" if dry_run else "数据清理已执行"),
            data={"cleanup": data},
            web_url=web_url("/settings"),
        )
    if action == "list_runs":
        limit = int((payload or {}).get("limit", 20))
        data = await client.request_json(
            "GET", "/maintenance/runs", params={"limit": max(1, min(limit, 100))}
        )
        rows = data if isinstance(data, list) else []
        return McpToolResult(
            summary=f"最近 {len(rows)} 条清理运行记录",
            data={"items": rows},
            web_url=web_url("/settings"),
        )
    raise ValueError(f"未知 action: {action}")


async def manage_access_and_audit(
    client: InternalBackendClient,
    *,
    action: str,
    user_id: int | None = None,
    role_id: int | None = None,
    payload: dict[str, Any] | None = None,
    filters: dict[str, Any] | None = None,
    page: int = 1,
    page_size: int = 20,
) -> McpToolResult:
    safe_page, safe_size = page_params(page, page_size, max_page_size=50)
    filters = filters or {}
    if action == "list_users":
        params = {
            key: filters.get(key) for key in _USER_FILTERS if filters.get(key) is not None
        }
        params.update({"page": safe_page, "page_size": safe_size})
        data = await client.request_json("GET", "/users", params=params)
        items = (data or {}).get("items", [])
        total = int((data or {}).get("total", 0))
        return McpToolResult(
            summary=f"共 {total} 个账号，本页 {len(items)} 个",
            data={"items": items},
            pagination=pagination(safe_page, safe_size, total),
            web_url=web_url("/access/users"),
        )
    if action == "get_user":
        require(user_id, "get_user 需要 user_id")
        data = await client.request_json("GET", f"/users/{user_id}")
        return McpToolResult(
            summary=f"账号 {data.get('username')} 详情",
            data={"user": data},
            web_url=web_url("/access/users"),
        )
    if action == "create_user":
        require(payload, "create_user 需要 payload（UserCreate 字段）")
        data = await client.request_json("POST", "/users", json_body=payload)
        return McpToolResult(
            summary=f"已创建账号 {data.get('username')}",
            data={"user": data},
            web_url=web_url("/access/users"),
        )
    if action == "update_user":
        require(user_id, "update_user 需要 user_id")
        require(payload, "update_user 需要 payload（UserUpdate 字段）")
        data = await client.request_json(
            "PATCH", f"/users/{user_id}", json_body=payload
        )
        return McpToolResult(
            summary=f"已更新账号 {user_id}",
            data={"user": data},
            web_url=web_url("/access/users"),
        )
    if action == "set_user_roles":
        require(user_id, "set_user_roles 需要 user_id")
        require(payload, "set_user_roles 需要 payload（role_ids 列表）")
        data = await client.request_json(
            "PUT", f"/users/{user_id}/roles", json_body=payload
        )
        return McpToolResult(
            summary=f"已更新账号 {user_id} 的角色",
            data={"user": data},
            web_url=web_url("/access/users"),
        )
    if action == "reset_password":
        require(user_id, "reset_password 需要 user_id")
        data = await client.request_json(
            "POST", f"/users/{user_id}/reset-password"
        )
        return McpToolResult(
            summary=f"已重置账号 {user_id} 密码，请把临时密码安全转交本人并提示首次登录改密",
            data={"reset": data},
            web_url=web_url("/access/users"),
            hints=["临时密码只在本响应中返回，请勿写入明文日志"],
        )
    if action == "unlock_user":
        require(user_id, "unlock_user 需要 user_id")
        data = await client.request_json("POST", f"/users/{user_id}/unlock")
        return McpToolResult(
            summary=f"已解锁账号 {user_id}",
            data={"user": data},
            web_url=web_url("/access/users"),
        )
    if action == "list_roles":
        data = await client.request_json("GET", "/roles")
        rows = data if isinstance(data, list) else (data or {}).get("items", [])
        return McpToolResult(
            summary=f"共 {len(rows)} 个角色",
            data={"items": rows},
            web_url=web_url("/access/roles"),
        )
    if action == "get_role":
        require(role_id, "get_role 需要 role_id")
        data = await client.request_json("GET", f"/roles/{role_id}")
        return McpToolResult(
            summary=f"角色 {role_id} 详情",
            data={"role": data},
            web_url=web_url("/access/roles"),
        )
    if action == "create_role":
        require(payload, "create_role 需要 payload（RoleCreate 字段）")
        data = await client.request_json("POST", "/roles", json_body=payload)
        return McpToolResult(
            summary=f"已创建角色 {data.get('code')}",
            data={"role": data},
            web_url=web_url("/access/roles"),
        )
    if action == "update_role":
        require(role_id, "update_role 需要 role_id")
        require(payload, "update_role 需要 payload（RoleUpdate 字段）")
        data = await client.request_json(
            "PATCH", f"/roles/{role_id}", json_body=payload
        )
        return McpToolResult(
            summary=f"已更新角色 {role_id}",
            data={"role": data},
            web_url=web_url("/access/roles"),
        )
    if action == "set_role_permissions":
        require(role_id, "set_role_permissions 需要 role_id")
        require(payload, "set_role_permissions 需要 payload（permission_codes 列表）")
        data = await client.request_json(
            "PUT", f"/roles/{role_id}/permissions", json_body=payload
        )
        return McpToolResult(
            summary=f"已更新角色 {role_id} 的权限",
            data={"role": data},
            web_url=web_url("/access/roles"),
        )
    if action == "delete_role":
        require(role_id, "delete_role 需要 role_id")
        data = await client.request_json("DELETE", f"/roles/{role_id}")
        return McpToolResult(
            summary=f"已删除角色 {role_id}",
            data={"result": data},
            web_url=web_url("/access/roles"),
        )
    if action == "permission_catalog":
        data = await client.request_json("GET", "/roles/permissions/catalog")
        rows = data if isinstance(data, list) else (data or {}).get("items", [])
        return McpToolResult(
            summary=f"权限目录共 {len(rows)} 项",
            data={"items": rows},
            web_url=web_url("/access/roles"),
        )
    if action == "list_audit_logs":
        params = {
            key: filters.get(key)
            for key in _AUDIT_FILTERS
            if filters.get(key) is not None
        }
        params.update({"page": safe_page, "page_size": safe_size})
        data = await client.request_json("GET", "/audit-logs", params=params)
        items = (data or {}).get("items", [])
        total = int((data or {}).get("total", 0))
        return McpToolResult(
            summary=f"共 {total} 条审计日志，本页 {len(items)} 条",
            data={"items": items},
            pagination=pagination(safe_page, safe_size, total),
            web_url=web_url("/access/audit"),
        )
    raise ValueError(f"未知 action: {action}")


def register(mcp: FastMCP, client: InternalBackendClient) -> None:
    @mcp.tool(
        name="manage_maintenance",
        title="数据保留策略与清理",
        annotations=_DESTRUCTIVE,
    )
    async def manage_maintenance_tool(
        action: Literal[
            "get_retention", "preview_cleanup", "run_cleanup", "list_runs"
        ],
        payload: dict[str, Any] | None = None,
    ) -> McpToolResult:
        """查看保留策略、预览待清理数据、执行清理与查历史清理记录。"""
        return await guarded(
            lambda: manage_maintenance(client, action=action, payload=payload),
            summary="数据治理操作",
        )

    @mcp.tool(
        name="manage_access_and_audit",
        title="用户、角色权限与审计日志",
        annotations=_DESTRUCTIVE,
    )
    async def manage_access_and_audit_tool(
        action: Literal[
            "list_users",
            "get_user",
            "create_user",
            "update_user",
            "set_user_roles",
            "reset_password",
            "unlock_user",
            "list_roles",
            "get_role",
            "create_role",
            "update_role",
            "set_role_permissions",
            "delete_role",
            "permission_catalog",
            "list_audit_logs",
        ],
        user_id: int | None = None,
        role_id: int | None = None,
        payload: dict[str, Any] | None = None,
        filters: dict[str, Any] | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> McpToolResult:
        """覆盖平台账号、角色、权限目录与操作审计查询。"""
        return await guarded(
            lambda: manage_access_and_audit(
                client,
                action=action,
                user_id=user_id,
                role_id=role_id,
                payload=payload,
                filters=filters,
                page=page,
                page_size=page_size,
            ),
            summary="访问与审计操作",
        )
