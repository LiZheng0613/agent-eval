"""域 2b：用例上游基线预览 / 对比 / 忽略（ARCH-009 §8.2）。

同步上游变更与审批处置（晋级 / 下发 / 批驳 / 撤回）统一由 ``manage_approvals`` 处理。
"""

from __future__ import annotations

from typing import Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from agent_eval.mcp.client import BackendError, InternalBackendClient
from agent_eval.mcp.confirm import ensure_confirmed
from agent_eval.mcp.formatter import web_url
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
]


async def manage_case_flow_impl(
    client: InternalBackendClient,
    *,
    action: str,
    case_id: int | None = None,
    confirm_token: str | None = None,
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
        params = {"case_id": cid}

        async def _ignore_preview() -> dict[str, Any]:
            try:
                diff: Any = await client.request_json(
                    "GET", f"/case-flow/cases/{cid}/upstream-diff"
                )
            except Exception:
                diff = None
            try:
                case: Any = await client.request_json("GET", f"/cases/{cid}")
            except BackendError as exc:
                # A4-07：ignore_upstream 后端仅要求 case:update；仅持写权限的 PAT
                # 预览 GET /cases/{cid} 会 403，降级为 case_id + 上游 Diff 摘要，
                # 保证两阶段确认仍可完成，不隐式追加 case:read 依赖。
                if exc.status_code != 403:
                    raise
                diff_info = diff if isinstance(diff, dict) else {}
                case = {
                    "id": cid,
                    "code": (
                        diff_info.get("case_code")
                        or diff_info.get("dev_case_code")
                        or diff_info.get("code")
                    ),
                    "name": (
                        diff_info.get("case_name")
                        or diff_info.get("dev_case_name")
                        or diff_info.get("name")
                    ),
                    "degraded": True,
                    "summary": f"用例 #{cid}（缺少 case:read，预览降级为 case_id 与上游 Diff 摘要）",
                }
            if not isinstance(case, dict):
                case = {
                    "id": cid,
                    "degraded": True,
                    "summary": f"用例 #{cid}（用例摘要响应格式异常，已降级为 case_id 预览）",
                }
            return {
                "action": "ignore_upstream",
                "case_id": cid,
                "case": case,
                "upstream_diff": diff,
                "effect": "将本地基线版本对齐到当前 QA 上游版本并保留本地调测稿；忽略后仍可重新对比上游",
            }

        # R1-D09：忽略上游会持久化本地基线版本，升级为两阶段 confirm_token 确认。
        pending = await ensure_confirmed(
            tool_name="manage_case_flow",
            action="ignore_upstream",
            params=params,
            confirm_token=confirm_token,
            preview_factory=_ignore_preview,
            summary=f"忽略用例 #{cid} 的 QA 上游版本（保留本地调测稿，不可自动恢复）",
            web_url=web_url(f"/cases/{cid}"),
            hints=["预览包含目标用例与上游字段级 Diff，确认无误后再携带 confirm_token 执行"],
        )
        if pending is not None:
            return pending
        data = await client.request_json(
            "POST", f"/case-flow/cases/{cid}/ignore-upstream"
        )
        return McpToolResult(
            summary=f"已忽略用例 #{cid} 的 QA 上游版本，保留本地调测稿",
            data=data,
        )
    # D6-02：直接同步覆盖（sync_upstream）后端已显式停用（恒 400 DIRECT_SYNC_DISABLED），
    # 不再作为可成功的 MCP 动作暴露；上游变更请经 QA 发起 QA→DEV 流转单（manage_approvals）。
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
        confirm_token: str | None = None,
        project_id: int | None = None,
        project_code: str | None = None,
    ) -> McpToolResult:
        """预览 / 对比 / 忽略上游基线；同步上游变更与审批流转请使用 manage_approvals（QA→DEV 流转单）。

        ``ignore_upstream`` 为两阶段确认：首次调用只返回目标用例与上游 Diff 预览及
        ``confirm_token``，需在 120 秒内携带相同参数与 ``confirm_token`` 再次调用才执行。
        预览时若令牌缺少 ``case:read``（仅持 ``case:update``）会降级为用例 ID 与 Diff 摘要。
        """

        async def _run() -> McpToolResult:
            async with project_scope(project_id, project_code):
                return await manage_case_flow_impl(
                    client,
                    action=action,
                    case_id=case_id,
                    confirm_token=confirm_token,
                )

        return await guarded(_run, summary="用例流转")


__all__ = ["manage_case_flow_impl", "register"]
