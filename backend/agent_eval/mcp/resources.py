"""12 个只读 ``agent-eval://`` Resource / Resource Template。

Resource 由客户端 / 用户挂载为上下文，复用工具层同一套取数逻辑，
默认对密钥做掩码，避免模型在无感知情况下读取明文凭据。
"""

from __future__ import annotations

from mcp.server.fastmcp import FastMCP

from agent_eval.mcp.client import BackendError, InternalBackendClient
from agent_eval.mcp.schemas import McpErrorDetail, McpToolResult


def _dump(result: McpToolResult) -> str:
    return result.model_dump_json(indent=2)


def _error(exc: Exception) -> str:
    if isinstance(exc, BackendError):
        return McpToolResult(
            ok=False,
            summary=f"资源读取失败：{exc.message}",
            error=McpErrorDetail(**exc.to_dict()),
        ).model_dump_json(indent=2)
    return McpToolResult(
        ok=False,
        summary=f"资源读取失败：{type(exc).__name__}",
    ).model_dump_json(indent=2)


def register_resources(mcp: FastMCP, client: InternalBackendClient) -> None:
    from agent_eval.mcp.tools import (
        cases,
        dashboard,
        executions,
        infra,
        ops,
        project_scope,
        tasks,
    )

    @mcp.resource(
        "agent-eval://me/projects",
        name="my_projects",
        title="我的项目清单",
        description="当前令牌可切换的业务域 / 项目清单与作用域。",
        mime_type="application/json",
    )
    async def my_projects() -> str:
        try:
            return _dump(await dashboard.get_my_context(client))
        except Exception as exc:
            return _error(exc)

    @mcp.resource(
        "agent-eval://me/inbox",
        name="my_inbox",
        title="我的通知收件箱",
        description="当前用户未读通知与 agent_hint（默认紧凑模式）。",
        mime_type="application/json",
    )
    async def my_inbox() -> str:
        try:
            return _dump(
                await dashboard.manage_notifications_impl(
                    client, action="inbox", unread_only=True, limit=20, compact=True
                )
            )
        except Exception as exc:
            return _error(exc)

    @mcp.resource(
        "agent-eval://overview/dashboard",
        name="dashboard_overview",
        title="质量大盘总览",
        description="平台整体质量态势：通过率、趋势、契约事实与数据集分布。",
        mime_type="application/json",
    )
    async def overview_dashboard() -> str:
        try:
            # R2-D12：项目级 Resource 与工具共用 project_scope 校验，未绑定项目返回 MCP_PROJECT_REQUIRED。
            async with project_scope():
                return _dump(await dashboard.dashboard_overview(client))
        except Exception as exc:
            return _error(exc)

    @mcp.resource(
        "agent-eval://environments",
        name="environments",
        title="被测环境清单",
        description="全部被测环境（默认掩码密码 / 密钥）。",
        mime_type="application/json",
    )
    async def environments() -> str:
        try:
            async with project_scope():
                return _dump(
                    await infra.manage_environment(
                        client, action="list", page_size=50, mask_secrets=True
                    )
                )
        except Exception as exc:
            return _error(exc)

    @mcp.resource(
        "agent-eval://models",
        name="models",
        title="模型注册清单",
        description="全部 LLM 模型注册信息（默认掩码 API Key）。",
        mime_type="application/json",
    )
    async def models() -> str:
        try:
            async with project_scope():
                return _dump(
                    await infra.manage_model(
                        client, action="list", page_size=50, mask_secrets=True
                    )
                )
        except Exception as exc:
            return _error(exc)

    @mcp.resource(
        "agent-eval://prompts",
        name="prompts",
        title="Prompt 模板清单",
        description="全部 Prompt 模板摘要。",
        mime_type="application/json",
    )
    async def prompts() -> str:
        try:
            async with project_scope():
                return _dump(
                    await infra.manage_prompt(client, action="list", page_size=50)
                )
        except Exception as exc:
            return _error(exc)

    @mcp.resource(
        "agent-eval://calibers",
        name="calibers",
        title="业务口径字典摘要",
        description="业务口径字典（前 50 条）。",
        mime_type="application/json",
    )
    async def calibers() -> str:
        try:
            async with project_scope():
                return _dump(
                    await ops.manage_caliber(client, action="list", page_size=50)
                )
        except Exception as exc:
            return _error(exc)

    @mcp.resource(
        "agent-eval://capabilities",
        name="capabilities",
        title="取数能力编码清单",
        description="已启用的取数能力编码（前 50 条）。",
        mime_type="application/json",
    )
    async def capabilities() -> str:
        try:
            async with project_scope():
                return _dump(
                    await ops.capability_and_datasource(
                        client,
                        action="list_capabilities",
                        is_active=True,
                        page_size=50,
                    )
                )
        except Exception as exc:
            return _error(exc)

    @mcp.resource(
        "agent-eval://cases/{case_id}",
        name="case_detail",
        title="用例详情与事实",
        description="按用例 ID 读取完整配置、事实取证进度与版本信息。",
        mime_type="application/json",
    )
    async def case_detail_resource(case_id: str) -> str:
        try:
            async with project_scope():
                return _dump(
                    await cases.case_detail(client, case_id=int(case_id))
                )
        except Exception as exc:
            return _error(exc)

    @mcp.resource(
        "agent-eval://tasks/{task_id}/failure-summary",
        name="task_failure_summary",
        title="任务失败聚合摘要",
        description="按任务 ID 读取状态/错误类型计数与 Top 失败用例（轻量聚合，不加载 Trace 原文）。",
        mime_type="application/json",
    )
    async def task_failure_summary_resource(task_id: str) -> str:
        try:
            async with project_scope():
                return _dump(
                    await executions.task_failure_summary(
                        client, task_id=int(task_id)
                    )
                )
        except Exception as exc:
            return _error(exc)

    @mcp.resource(
        "agent-eval://tasks/{task_id}",
        name="task_progress",
        title="任务进度与指标",
        description="按任务 ID 读取当前进度、通过率、时延与 ETA。",
        mime_type="application/json",
    )
    async def task_progress_resource(task_id: str) -> str:
        try:
            async with project_scope():
                return _dump(
                    await tasks.task_progress(client, task_id=int(task_id))
                )
        except Exception as exc:
            return _error(exc)

    @mcp.resource(
        "agent-eval://executions/{execution_id}/trace",
        name="execution_trace",
        title="执行全链路 Trace",
        description="按执行 ID 读取逐轮对话、工具调用、判分与人工标注（已裁剪重字段）。",
        mime_type="application/json",
    )
    async def execution_trace_resource(execution_id: str) -> str:
        try:
            async with project_scope():
                return _dump(
                    await executions.execution_trace(
                        client, execution_id=int(execution_id)
                    )
                )
        except Exception as exc:
            return _error(exc)


__all__ = ["register_resources"]
