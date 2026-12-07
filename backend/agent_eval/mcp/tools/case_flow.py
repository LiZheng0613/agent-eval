"""域 2b：用例上游基线预览 / 对比 / 同步 / 忽略（ARCH-009 §8.2）。

审批处置（晋级 / 下发 / 批驳 / 撤回）统一由 ``manage_approvals`` 处理。
"""

from __future__ import annotations

from typing import Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from agent_eval.mcp.client import InternalBackendClient
from agent_eval.mcp.schemas import McpToolResult
from agent_eval.mcp.tools import guarded, project_scope, require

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
    "list_upstream_updates",
    "get_upstream_diff",
    "ignore_upstream",
    "sync_upstream",
]


async def manage_case_flow_impl(
    client: InternalBackendClient,
    *,
    action: str,
    case_id: int | None = None,
) -> McpToolResult:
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
    if action == "ignore_upstream":
        cid = int(require(case_id, "需要 case_id"))
        data = await client.request_json(
            "POST", f"/case-flow/cases/{cid}/ignore-upstream"
        )
        return McpToolResult(
            summary=f"已忽略用例 #{cid} 的 QA 上游版本，保留本地调测稿",
            data=data,
        )
    if action == "sync_upstream":
        cid = int(require(case_id, "需要 case_id"))
        data = await client.request_json(
            "POST", f"/case-flow/cases/{cid}/sync-upstream"
        )
        return McpToolResult(summary=f"已同步用例 #{cid} 的上游基线", data=data)
    raise ValueError(f"未知的 manage_case_flow action: {action}")


def register(mcp: FastMCP, client: InternalBackendClient) -> None:
    @mcp.tool(
        name="manage_case_flow",
        title="用例上游基线与流转查询",
        annotations=_MANAGE,
    )
    async def manage_case_flow(
        action: Actions,
        case_id: int | None = None,
        project_id: int | None = None,
        project_code: str | None = None,
    ) -> McpToolResult:
        """预览 / 对比 / 同步 / 忽略上游基线；审批流转请使用 manage_approvals。"""

        async def _run() -> McpToolResult:
            async with project_scope(project_id, project_code):
                return await manage_case_flow_impl(
                    client, action=action, case_id=case_id
                )

        return await guarded(_run, summary="用例流转")


__all__ = ["manage_case_flow_impl", "register"]
