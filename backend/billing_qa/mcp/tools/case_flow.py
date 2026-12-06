"""域 2b：用例流转 / 晋级审批 MCP 工具（ARCH-007 §6.3）。"""

from __future__ import annotations

from typing import Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from billing_qa.mcp.client import InternalBackendClient
from billing_qa.mcp.confirm import consume_confirm_token, issue_confirm_token
from billing_qa.mcp.schemas import McpToolResult
from billing_qa.mcp.tools import guarded, page_params, project_scope, require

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
    "list_promotions",
    "get_promotion_detail",
    "get_promotion_evidence_trace",
    "list_upstream_updates",
    "get_upstream_diff",
    "submit_promotion",
    "withdraw",
    "approve",
    "request_changes",
    "reject",
    "ignore_upstream",
]
_BLOCKING_ACTIONS = frozenset(
    {
        "list_promotions",
        "get_promotion_detail",
        "get_promotion_evidence_trace",
        "list_upstream_updates",
        "get_upstream_diff",
    }
)


async def manage_case_flow_impl(
    client: InternalBackendClient,
    *,
    action: str,
    promotion_id: int | None = None,
    case_id: int | None = None,
    case_ids: list[int] | None = None,
    status: str | None = None,
    box: str | None = None,
    note: str | None = None,
    comment: str | None = None,
    preserve_golden: bool = False,
    confirm_token: str | None = None,
    page: int = 1,
    page_size: int = 20,
) -> McpToolResult:
    safe_page, safe_size = page_params(page, page_size)
    if action == "list_promotions":
        data = await client.request_json(
            "GET",
            "/case-flow/promotions",
            params={
                "status": status,
                "box": box,
                "page": safe_page,
                "page_size": safe_size,
            },
        )
        items = data.get("items", []) if isinstance(data, dict) else []
        return McpToolResult(
            summary=f"返回 {len(items)} 张在途 / 历史流转单",
            data=data if isinstance(data, dict) else {"items": items},
        )
    if action == "get_promotion_detail":
        pid = int(require(promotion_id, "需要 promotion_id"))
        data = await client.request_json("GET", f"/case-flow/promotions/{pid}")
        return McpToolResult(
            summary=f"已读取流转单 #{pid} 的快照 Diff、门禁报告与证据摘要",
            data=data if isinstance(data, dict) else {"detail": data},
        )
    if action == "get_promotion_evidence_trace":
        pid = int(require(promotion_id, "需要 promotion_id"))
        data = await client.request_json(
            "GET", f"/case-flow/promotions/{pid}/evidence-trace"
        )
        return McpToolResult(
            summary=f"已读取流转单 #{pid} 附带的受控执行 Trace",
            data=data if isinstance(data, dict) else {"trace": data},
        )
    if action == "list_upstream_updates":
        data = await client.request_json("GET", "/case-flow/upstream-updates")
        rows = data if isinstance(data, list) else []
        return McpToolResult(
            summary=f"发现 {len(rows)} 条 DEV 用例的上游更新",
            data={"items": rows},
        )
    if action == "get_upstream_diff":
        cid = int(require(case_id, "需要 case_id"))
        data = await client.request_json(
            "GET", f"/case-flow/cases/{cid}/upstream-diff"
        )
        return McpToolResult(
            summary=f"已返回用例 #{cid} 与 QA 上游的字段级 Diff",
            data=data if isinstance(data, dict) else {"diff": data},
        )
    if action == "submit_promotion":
        ids = [int(item) for item in (case_ids or [])]
        if not ids:
            raise ValueError("submit_promotion 需要 case_ids")
        data = await client.request_json(
            "POST",
            "/case-flow/promotions",
            json_body={"source_case_ids": ids, "note": note},
        )
        return McpToolResult(
            summary=f"已提交 {len(ids)} 条用例的流转单，等待对方审批",
            data={"items": data if isinstance(data, list) else [data]},
        )
    if action == "withdraw":
        pid = int(require(promotion_id, "需要 promotion_id"))
        data = await client.request_json(
            "POST", f"/case-flow/promotions/{pid}/withdraw"
        )
        return McpToolResult(summary=f"已撤回流转单 #{pid}", data=data)
    if action == "approve":
        pid = int(require(promotion_id, "需要 promotion_id"))
        params = {"promotion_id": pid, "preserve_golden": bool(preserve_golden)}
        if not await consume_confirm_token(
            confirm_token, tool_name="manage_case_flow", action="approve", params=params
        ):
            preview = await client.request_json(
                "GET", f"/case-flow/promotions/{pid}"
            )
            return await issue_confirm_token(
                tool_name="manage_case_flow",
                action="approve",
                params=params,
                preview=preview,
                summary=f"批准并事务合入流转单 #{pid}（不可撤销）",
            )
        data = await client.request_json(
            "POST",
            f"/case-flow/promotions/{pid}/approve",
            json_body={"comment": comment, "preserve_golden": bool(preserve_golden)},
        )
        return McpToolResult(summary=f"已批准并合入流转单 #{pid}", data=data)
    if action in {"request_changes", "reject"}:
        pid = int(require(promotion_id, "需要 promotion_id"))
        path = "request-changes" if action == "request_changes" else "reject"
        data = await client.request_json(
            "POST",
            f"/case-flow/promotions/{pid}/{path}",
            json_body={"comment": comment},
        )
        return McpToolResult(
            summary=f"已{'退回修改' if action == 'request_changes' else '拒绝'}流转单 #{pid}",
            data=data,
        )
    if action == "ignore_upstream":
        cid = int(require(case_id, "需要 case_id"))
        data = await client.request_json(
            "POST", f"/case-flow/cases/{cid}/ignore-upstream"
        )
        return McpToolResult(
            summary=f"已忽略用例 #{cid} 的 QA 上游版本，保留本地调测稿",
            data=data,
        )
    raise ValueError(f"未知的 manage_case_flow action: {action}")


def register(mcp: FastMCP, client: InternalBackendClient) -> None:
    @mcp.tool(
        name="manage_case_flow",
        title="用例流转与晋级审批",
        annotations=_MANAGE,
    )
    async def manage_case_flow(
        action: Actions,
        promotion_id: int | None = None,
        case_id: int | None = None,
        case_ids: list[int] | None = None,
        status: str | None = None,
        box: str | None = None,
        note: str | None = None,
        comment: str | None = None,
        preserve_golden: bool = False,
        confirm_token: str | None = None,
        page: int = 1,
        page_size: int = 20,
        project_id: int | None = None,
        project_code: str | None = None,
    ) -> McpToolResult:
        """查询 / 提交 / 审批 / 流转用例。approve 需两阶段 confirm_token。"""

        async def _run() -> McpToolResult:
            async with project_scope(project_id, project_code):
                return await manage_case_flow_impl(
                    client,
                    action=action,
                    promotion_id=promotion_id,
                    case_id=case_id,
                    case_ids=case_ids,
                    status=status,
                    box=box,
                    note=note,
                    comment=comment,
                    preserve_golden=preserve_golden,
                    confirm_token=confirm_token,
                    page=page,
                    page_size=page_size,
                )

        return await guarded(_run, summary="用例流转")


__all__ = ["manage_case_flow_impl", "register"]