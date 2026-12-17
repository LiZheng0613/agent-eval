"""域 7：数据治理与用户/角色/审计管理（2 个工具）。"""

from __future__ import annotations

from typing import Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from agent_eval.core.config import settings
from agent_eval.mcp.client import BackendError, InternalBackendClient
from agent_eval.mcp.confirm import consume_confirm_token, ensure_confirmed, issue_confirm_token
from agent_eval.mcp.formatter import pagination, web_url
from agent_eval.mcp.schemas import McpToolResult
from agent_eval.mcp.tools import guarded, page_params, project_scope, require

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


async def _run_cleanup(client: InternalBackendClient, body: dict[str, Any]) -> McpToolResult:
    """``POST /maintenance/cleanup/run``：适配 202 异步受理 + 真实清理两阶段确认（R2 FINAL-29/31）。

    * ``dry_run`` 缺省时沿用服务端 ``CLEANUP_DRY_RUN``；仅「真实删除」需要二次确认；
    * 第一次调用返回清理预览 + 一次性 ``confirm_token``（120s），不执行任何删除；
    * 携带有效 ``confirm_token`` 再次调用才真正提交；token 永不透传给后端 API；
    * 后端返回 202（run_id / PENDING），这里不再同步死等清理完成。
    """
    params = {key: value for key, value in body.items() if key != "confirm_token"}
    raw_dry_run = params.get("dry_run")
    effective_dry_run = (
        settings.cleanup_dry_run if raw_dry_run is None else bool(raw_dry_run)
    )
    if not effective_dry_run and not await consume_confirm_token(
        body.get("confirm_token"),
        tool_name="manage_maintenance",
        action="run_cleanup",
        params=params,
    ):
        preview = await client.request_json(
            "POST", "/maintenance/cleanup/preview", json_body=params
        )
        return await issue_confirm_token(
            tool_name="manage_maintenance",
            action="run_cleanup",
            params=params,
            preview=preview,
            summary="真实数据清理（dry_run=false）",
            web_url=web_url("/settings"),
            hints=["可先调用 preview_cleanup 查看待清理数据规模"],
        )
    data = await client.request_json(
        "POST", "/maintenance/cleanup/run", json_body=params
    )
    payload = data if isinstance(data, dict) else {}
    run_id = payload.get("run_id")
    return McpToolResult(
        summary=(
            "数据清理预演已受理，后台执行中"
            if effective_dry_run
            else "数据清理已受理，后台执行中"
        ),
        data={
            "cleanup": {
                **payload,
                "run_id": run_id,
                "status": payload.get("status") or "PENDING",
                "dry_run": effective_dry_run,
            }
        },
        web_url=web_url("/settings"),
        hints=[
            "清理为异步执行（202 Accepted），请稍后调用 manage_maintenance(action=\"list_runs\") 查看 run_id 对应的运行状态",
        ],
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
        return await _run_cleanup(client, payload or {})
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
    confirm_token: str | None = None,
) -> McpToolResult:
    safe_page, safe_size = page_params(page, page_size, max_page_size=50)
    filters = filters or {}
    if action == "reset_password":
        require(user_id, "reset_password 需要 user_id")
        # AUDIT-031：重置他人密码不可逆（覆盖密码哈希 + 吊销全部会话 / 令牌），必须两阶段确认
        pending = await ensure_confirmed(
            tool_name="manage_access_and_audit",
            action=action,
            params={"user_id": int(user_id)},
            confirm_token=confirm_token,
            preview_factory=lambda: client.request_json("GET", f"/users/{user_id}"),
            summary=f"重置账号 {user_id} 的密码并踢掉其全部会话（不可撤销）",
            web_url=web_url("/access/users"),
        )
        if pending is not None:
            return pending
        data = await client.request_json("POST", f"/users/{user_id}/reset-password")
        return McpToolResult(
            summary=f"已重置账号 {user_id} 密码，请把临时密码安全转交本人并提示首次登录改密",
            data={"reset": data},
            web_url=web_url("/access/users"),
            hints=["临时密码只在本响应中返回，请勿写入明文日志"],
        )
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
        # AUDIT-031：删除角色不可撤销，必须两阶段确认
        pending = await ensure_confirmed(
            tool_name="manage_access_and_audit",
            action=action,
            params={"role_id": int(role_id)},
            confirm_token=confirm_token,
            preview_factory=lambda: client.request_json("GET", f"/roles/{role_id}"),
            summary=f"删除角色 {role_id}（不可撤销，仍被引用时后端会拒绝）",
            web_url=web_url("/access/roles"),
        )
        if pending is not None:
            return pending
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


async def manage_ops_workers_impl(
    client: InternalBackendClient,
    *,
    action: str,
    worker_id: str | None = None,
    keep_version: str | None = None,
    confirm_token: str | None = None,
) -> McpToolResult:
    if action == "list_workers":
        data = await client.request_json("GET", "/ops/workers")
        return McpToolResult(summary="已返回 Worker 池状态", data=data)
    if action == "storage_summary":
        data = await client.request_json("GET", "/ops/storage-summary")
        return McpToolResult(summary="已返回存储总览", data=data)
    if action == "drain_worker":
        wid = str(require(worker_id, "drain_worker 需要 worker_id"))
        params = {"action": action, "worker_id": wid}
        if not await consume_confirm_token(
            confirm_token,
            tool_name="manage_ops_workers",
            action=action,
            params=params,
        ):
            preview = await client.request_json("GET", "/ops/workers")
            return await issue_confirm_token(
                tool_name="manage_ops_workers",
                action=action,
                params=params,
                preview=preview,
                summary=f"软排空 Worker {wid}（不再接新任务，等待在途任务收敛）",
            )
        data = await client.request_json("POST", f"/ops/workers/{wid}/drain")
        return McpToolResult(summary=f"已触发 Worker {wid} 软排空", data=data)
    if action == "drain_old":
        # R1-A34：keep_version 为后端必填参数；缺失必须在 stage1 之前校验并返回明确错误。
        raw_keep_version = require(
            keep_version, "drain_old 需要 keep_version（要保留的 Worker 版本）"
        )
        keep = str(raw_keep_version).strip()
        if not keep:
            raise BackendError(
                422,
                "VALIDATION_ERROR",
                "drain_old 需要 keep_version（要保留的 Worker 版本）",
                hint="请补充必填参数后重试",
            )
        params = {"action": action, "keep_version": keep}
        if not await consume_confirm_token(
            confirm_token,
            tool_name="manage_ops_workers",
            action=action,
            params=params,
        ):
            preview = await client.request_json("GET", "/ops/workers")
            return await issue_confirm_token(
                tool_name="manage_ops_workers",
                action=action,
                params=params,
                preview=preview,
                summary=f"软排空所有非 {keep} 版本 Worker（不可撤销）",
                hints=[f"将保留版本 {keep} 的 Worker，其余旧版本进入 DRAINING"],
            )
        data = await client.request_json(
            "POST",
            "/ops/workers/drain-old",
            json_body={"keep_version": keep},
        )
        return McpToolResult(
            summary=f"已触发旧版本 Worker 软排空（保留版本 {keep}）", data=data
        )
    raise ValueError(f"未知的 manage_ops_workers action: {action}")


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
        confirm_token: str | None = None,
        project_id: int | None = None,
        project_code: str | None = None,
    ) -> McpToolResult:
        """查看保留策略、预览待清理数据、执行清理与查历史清理记录。

        ``run_cleanup`` 真实清理（dry_run=false）为两阶段确认：首次调用只返回预览与
        ``confirm_token``，需在 120 秒内携带相同参数与 ``confirm_token`` 再次调用才执行。

        D6-06：全部动作的 REST 依赖项目上下文（``maintenance:read/write`` 为 PROJECT 作用域），
        连接头未绑定项目时必须显式传入 ``project_id`` 或 ``project_code``。
        """
        merged = dict(payload or {})
        if confirm_token is not None:
            merged["confirm_token"] = confirm_token

        async def _run() -> McpToolResult:
            async with project_scope(project_id, project_code):
                return await manage_maintenance(client, action=action, payload=merged)

        return await guarded(_run, summary="数据治理操作")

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
        confirm_token: str | None = None,
    ) -> McpToolResult:
        """覆盖平台账号、角色、权限目录与操作审计查询。

        ``reset_password`` / ``delete_role`` 为两阶段确认：首次调用只返回目标快照与
        ``confirm_token``，需在 120 秒内携带相同参数与 ``confirm_token`` 再次调用才执行。
        """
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
                confirm_token=confirm_token,
            ),
            summary="访问与审计操作",
        )

    @mcp.tool(
        name="manage_ops_workers",
        title="算力池 Worker 运维",
        annotations=_DESTRUCTIVE,
    )
    async def manage_ops_workers(
        action: Literal["list_workers", "storage_summary", "drain_worker", "drain_old"],
        worker_id: str | None = None,
        keep_version: str | None = None,
        confirm_token: str | None = None,
    ) -> McpToolResult:
        """仅 GLOBAL 超管令牌可见；drain_worker / drain_old 需两阶段确认。

        ``drain_old`` 必须提供 ``keep_version``（要保留的 Worker 版本号），首阶段仅
        返回 Worker 池预览与确认令牌，确认后携带相同 ``keep_version`` 再次调用才执行。
        """

        async def _run() -> McpToolResult:
            return await manage_ops_workers_impl(
                client,
                action=action,
                worker_id=worker_id,
                keep_version=keep_version,
                confirm_token=confirm_token,
            )

        return await guarded(_run, summary="Worker 运维")
