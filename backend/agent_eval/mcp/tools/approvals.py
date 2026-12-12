"""ARCH-009 §8.2：统一审批 MCP 工具 ``manage_approvals``。"""

from __future__ import annotations

from typing import Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from agent_eval.mcp.client import InternalBackendClient
from agent_eval.mcp.confirm import (
    consume_confirm_token,
    ensure_confirmed,
    issue_confirm_token,
)
from agent_eval.mcp.schemas import McpToolResult
from agent_eval.mcp.tools import guarded, page_params, project_scope, require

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

Actions = Literal[
    "list",
    "summary",
    "get",
    "get_evidence_trace",
    "submit",
    "approve",
    "reject",
    "request_changes",
    "withdraw",
    "resubmit",
]

_COMPACT_FIELDS = (
    "id",
    "kind",
    "category",
    "status",
    "title",
    "resource_type",
    "resource_id",
    "requested_by_name",
    "created_at",
    "deep_link",
)


def _compact(item: dict[str, Any]) -> dict[str, Any]:
    return {key: item.get(key) for key in _COMPACT_FIELDS}


def _clean(payload: dict[str, Any] | None) -> dict[str, Any]:
    return {key: value for key, value in (payload or {}).items() if value is not None}


async def manage_approvals_impl(
    client: InternalBackendClient,
    *,
    action: str,
    approval_id: int | None = None,
    kind: str | None = None,
    resource_type: str | None = None,
    resource_id: int | None = None,
    case_ids: list[int] | None = None,
    env_id: int | None = None,
    project_id: int | None = None,
    domain_id: int | None = None,
    domain_ids: list[int] | None = None,
    requested_role_id: int | None = None,
    candidate_id: int | None = None,
    domain_code: str | None = None,
    domain_name: str | None = None,
    description: str | None = None,
    stages: list[str] | None = None,
    note: str | None = None,
    comment: str | None = None,
    box: str = "incoming",
    status: str | None = None,
    approved_role_id: int | None = None,
    preserve_golden: bool = False,
    overwrite_existing: bool = False,
    credential_patch: dict[str, Any] | None = None,
    confirm_no_auth: bool = False,
    break_glass: bool = False,
    confirm_token: str | None = None,
    compact: bool = True,
    page: int = 1,
    page_size: int = 20,
) -> McpToolResult:
    safe_page, safe_size = page_params(page, page_size)
    if action == "list":
        data = await client.request_json(
            "GET",
            "/approvals",
            params={
                "box": box,
                "kind": kind,
                "status": status,
                "page": safe_page,
                "page_size": safe_size,
            },
        )
        items = data.get("items", []) if isinstance(data, dict) else []
        if compact:
            items = [_compact(item) for item in items]
        return McpToolResult(
            summary=f"返回 {len(items)} 张审批单",
            data={"items": items, "total": (data or {}).get("total", len(items))},
        )
    if action == "summary":
        data = await client.request_json("GET", "/approvals/summary")
        return McpToolResult(summary="已返回审批中心计数", data=data)
    if action in {"get", "get_evidence_trace"}:
        aid = int(require(approval_id, "需要 approval_id"))
        path = f"/approvals/{aid}"
        if action == "get_evidence_trace":
            path += "/evidence-trace"
        data = await client.request_json("GET", path)
        return McpToolResult(
            summary=f"已读取审批单 #{aid}" + ("附带的执行证据" if action.endswith("trace") else "详情"),
            data=data,
        )
    if action == "submit":
        if not kind:
            raise ValueError("submit 需要 kind（11 种审批类型之一）")
        body: dict[str, Any] = {"kind": kind, "note": note}
        if resource_type:
            body["resource_type"] = resource_type
        if resource_id is not None:
            body["resource_id"] = int(resource_id)
        if case_ids:
            body["case_ids"] = [int(item) for item in case_ids]
        if candidate_id is not None:
            body["candidate_id"] = int(candidate_id)
        if env_id is not None:
            body["env_id"] = int(env_id)
        if project_id is not None:
            body["project_id"] = int(project_id)
        if domain_id is not None:
            body["domain_id"] = int(domain_id)
        if domain_ids:
            body["domain_ids"] = [int(item) for item in domain_ids]
        if requested_role_id is not None:
            body["requested_role_id"] = int(requested_role_id)
        if domain_code:
            body["domain_code"] = domain_code
        if domain_name:
            body["domain_name"] = domain_name
        if description:
            body["description"] = description
        if stages:
            body["stages"] = [str(item) for item in stages]
        if overwrite_existing:
            body["overwrite_existing"] = True
        data = await client.request_json("POST", "/approvals", json_body=body)
        return McpToolResult(
            summary=f"已提交 {data.get('count', 0)} 张审批单",
            data=data,
            web_url="/approvals",
        )
    if action == "approve":
        aid = int(require(approval_id, "需要 approval_id"))
        params = {
            "approval_id": aid,
            "comment": comment,
            "approved_role_id": approved_role_id,
            "preserve_golden": bool(preserve_golden),
            "overwrite_existing": bool(overwrite_existing),
            "credential_patch": credential_patch,
            "confirm_no_auth": bool(confirm_no_auth),
            "break_glass": bool(break_glass),
        }
        if not await consume_confirm_token(
            confirm_token,
            tool_name="manage_approvals",
            action="approve",
            params=params,
        ):
            preview = await client.request_json("GET", f"/approvals/{aid}")
            return await issue_confirm_token(
                tool_name="manage_approvals",
                action="approve",
                params=params,
                preview=preview,
                summary=f"审批通过并执行审批单 #{aid}（不可撤销）",
            )
        data = await client.request_json(
            "POST",
            f"/approvals/{aid}/approve",
            json_body=_clean(
                {
                    "comment": comment,
                    "approved_role_id": approved_role_id,
                    "preserve_golden": preserve_golden,
                    "overwrite_existing": overwrite_existing,
                    "credential_patch": credential_patch,
                    "confirm_no_auth": confirm_no_auth,
                    "break_glass": break_glass,
                }
            ),
        )
        return McpToolResult(summary=f"已审批通过审批单 #{aid}", data=data)
    if action in {"reject", "request_changes"}:
        aid = int(require(approval_id, "需要 approval_id"))
        comment_value = require(comment, "需要 comment")
        # AUDIT-031：拒绝 / 退回同样会终结审批单（不可撤销），必须两阶段确认
        params = {"approval_id": aid, "comment": comment_value}
        pending = await ensure_confirmed(
            tool_name="manage_approvals",
            action=action,
            params=params,
            confirm_token=confirm_token,
            preview_factory=lambda: client.request_json("GET", f"/approvals/{aid}"),
            summary=f"{'拒绝' if action == 'reject' else '退回修改'}审批单 #{aid}（不可撤销）",
        )
        if pending is not None:
            return pending
        path = "reject" if action == "reject" else "request-changes"
        data = await client.request_json(
            "POST",
            f"/approvals/{aid}/{path}",
            json_body={"comment": comment_value},
        )
        return McpToolResult(
            summary=f"已{'拒绝' if action == 'reject' else '退回修改'}审批单 #{aid}",
            data=data,
        )
    if action in {"withdraw", "resubmit"}:
        aid = int(require(approval_id, "需要 approval_id"))
        data = await client.request_json(
            "POST",
            f"/approvals/{aid}/{action}",
            json_body=_clean({"comment": comment}),
        )
        return McpToolResult(
            summary=f"已{'撤回' if action == 'withdraw' else '重新提交'}审批单 #{aid}",
            data=data,
        )
    raise ValueError(f"未知的 manage_approvals action: {action}")


def register(mcp: FastMCP, client: InternalBackendClient) -> None:
    @mcp.tool(
        name="manage_approvals",
        title="统一审批中心",
        annotations=_MANAGE,
    )
    async def manage_approvals(
        action: Actions,
        approval_id: int | None = None,
        kind: str | None = None,
        resource_type: str | None = None,
        resource_id: int | None = None,
        case_ids: list[int] | None = None,
        env_id: int | None = None,
        project_id: int | None = None,
        domain_id: int | None = None,
        domain_ids: list[int] | None = None,
        requested_role_id: int | None = None,
        candidate_id: int | None = None,
        domain_code: str | None = None,
        domain_name: str | None = None,
        description: str | None = None,
        stages: list[str] | None = None,
        note: str | None = None,
        comment: str | None = None,
        box: str = "incoming",
        status: str | None = None,
        approved_role_id: int | None = None,
        preserve_golden: bool = False,
        overwrite_existing: bool = False,
        credential_patch: dict[str, Any] | None = None,
        confirm_no_auth: bool = False,
        break_glass: bool = False,
        confirm_token: str | None = None,
        compact: bool = True,
        page: int = 1,
        page_size: int = 20,
        project_code: str | None = None,
    ) -> McpToolResult:
        """统一提交 / 查询 / 审批 / 撤回。approve / reject / request_changes 强制两阶段 confirm_token。

        参数语义（MCP-10）：``project_id`` 在本工具中有两重含义——
        ① **作用域参数**：与其他工具一致，经 ``project_scope`` 决定本次请求的项目上下文；
           连接已绑定项目时必须与绑定项目一致，否则返回 ``MCP_PROJECT_LOCKED``；
        ② **业务字段**：仅 ``submit`` 动作把它写入请求体，表示审批单的目标项目。
        个人令牌只能查看 / 处置令牌范围（项目锁 / 白名单 / 连接绑定项目）内的审批单。
        """

        async def _run() -> McpToolResult:
            async with project_scope(project_id, project_code):
                return await manage_approvals_impl(
                    client,
                    action=action,
                    approval_id=approval_id,
                    kind=kind,
                    resource_type=resource_type,
                    resource_id=resource_id,
                    case_ids=case_ids,
                    env_id=env_id,
                    project_id=project_id,
                    domain_id=domain_id,
                    domain_ids=domain_ids,
                    requested_role_id=requested_role_id,
                    candidate_id=candidate_id,
                    domain_code=domain_code,
                    domain_name=domain_name,
                    description=description,
                    stages=stages,
                    note=note,
                    comment=comment,
                    box=box,
                    status=status,
                    approved_role_id=approved_role_id,
                    preserve_golden=preserve_golden,
                    overwrite_existing=overwrite_existing,
                    credential_patch=credential_patch,
                    confirm_no_auth=confirm_no_auth,
                    break_glass=break_glass,
                    confirm_token=confirm_token,
                    compact=compact,
                    page=page,
                    page_size=page_size,
                )

        return await guarded(_run, summary="统一审批")


__all__ = ["manage_approvals_impl", "register"]
