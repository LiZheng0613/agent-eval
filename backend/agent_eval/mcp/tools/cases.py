"""域 2：用例资产全生命周期（8 个工具）。"""

from __future__ import annotations

import asyncio
from typing import Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from agent_eval.core.config import settings
from agent_eval.mcp.client import InternalBackendClient
from agent_eval.mcp.confirm import consume_confirm_token, ensure_confirmed, issue_confirm_token
from agent_eval.mcp.formatter import (
    bounded_payload,
    pagination,
    resource_ref,
    web_url,
)
from agent_eval.mcp.schemas import McpToolResult
from agent_eval.mcp.tools import guarded, page_params, project_scope, require
from agent_eval.services.io.excel import export_cases_xlsx, parse_excel

_READ = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)
_WRITE = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=True,
    idempotentHint=False,
    openWorldHint=False,
)
_SANDBOX = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=False,
    openWorldHint=True,
)
_CASE_FILTER_KEYS = (
    "case_type",
    "status",
    "tag",
    "environment_id",
    "grading_mode",
    "review_status",
    "keyword",
    "ids",
    "case_tier",
    "risk_level",
    "priority",
    "exec_env_id",
    "exec_status",
    "lucky_pass_only",
    "custom_filters",
)

# 检索列表只返回摘要字段，避免一次 20~50 条 CaseOut 全字段撑爆上下文。
_CASE_SUMMARY_FIELDS = (
    "id",
    "code",
    "name",
    "case_type",
    "status",
    "priority",
    "grading_mode",
    "review_status",
    "current_version",
    "environment_id",
    "environment_name",
    "tags",
    "risk_level",
    "owner",
    "custom_fields",
    "exec_stat",
    "updated_at",
)


def summarize_case(item: dict[str, Any]) -> dict[str, Any]:
    """把完整 CaseOut 裁剪为 Agent 决策所需的摘要字段。"""
    summary = {
        field: item.get(field) for field in _CASE_SUMMARY_FIELDS if field in item
    }
    custom_fields = item.get("custom_fields")
    summary["custom_fields"] = (
        custom_fields if isinstance(custom_fields, dict) else {}
    )
    stat = item.get("exec_stat")
    if isinstance(stat, dict):
        summary["exec_stat"] = {
            key: stat.get(key)
            for key in (
                "env_scope_key",
                "last_status",
                "last_pass_flag",
                "last_lucky_pass",
                "last_finished_at",
                "pass_rate_20",
                "fail_streak",
                "flaky_score",
                "coverage_30d",
                "trend",
            )
        }
    else:
        summary.pop("exec_stat", None)
    return summary


async def search_cases(
    client: InternalBackendClient,
    *,
    keyword: str | None = None,
    case_type: str | None = None,
    status: str | None = None,
    grading_mode: str | None = None,
    review_status: str | None = None,
    tag: str | None = None,
    environment_id: int | None = None,
    exec_status: str | None = None,
    case_tier: str | None = None,
    priority: str | None = None,
    exec_env_id: int | None = None,
    lucky_pass_only: bool = False,
    custom_filters: str | None = None,
    page: int = 1,
    page_size: int = 20,
) -> McpToolResult:
    safe_page, safe_size = page_params(page, page_size, max_page_size=50)
    data = await client.request_json(
        "GET",
        "/cases",
        params={
            "keyword": keyword,
            "case_type": case_type,
            "status": status,
            "grading_mode": grading_mode,
            "review_status": review_status,
            "tag": tag,
            "environment_id": environment_id,
            "exec_status": exec_status,
            "case_tier": case_tier,
            "priority": priority,
            "exec_env_id": exec_env_id,
            "lucky_pass_only": lucky_pass_only or None,
            "custom_filters": custom_filters,
            "page": safe_page,
            "page_size": safe_size,
        },
    )
    items = (data or {}).get("items", [])
    total = int((data or {}).get("total", 0))
    compact_items = [
        summarize_case(item) for item in items if isinstance(item, dict)
    ]
    return McpToolResult(
        summary=f"检索到 {total} 条用例，本页 {len(compact_items)} 条（摘要字段）",
        data={"items": compact_items},
        pagination=pagination(safe_page, safe_size, total),
        web_url=web_url("/cases"),
        hints=["使用 get_case_detail 查看完整配置，或 debug_case_sandbox 直接试跑"],
    )


async def case_detail(
    client: InternalBackendClient,
    *,
    case_id: int,
    include_facts: bool = True,
) -> McpToolResult:
    detail = await client.request_json("GET", f"/cases/{case_id}")
    facts: Any = None
    truncated = False
    if include_facts:
        facts = await client.request_json("GET", f"/cases/{case_id}/facts")
        # MCP-14：事实取证记录可能很大，按字节上限裁剪并显式标记截断
        facts, truncated = bounded_payload(facts, max_bytes=settings.mcp_raw_max_bytes * 4)
    return McpToolResult(
        summary=f"用例 {detail.get('code')} 当前版本 v{detail.get('current_version')}",
        data={"case": detail, "facts": facts},
        truncated=truncated,
        web_url=web_url(f"/cases/{case_id}"),
        resource_links=[
            resource_ref(f"agent-eval://cases/{case_id}", f"用例 {case_id}")
        ],
        hints=(
            ["事实取证记录过大已被截断，可通过资源链接分页读取"]
            if truncated
            else [
                "可用 get_case_revisions 查看历史版本，或 get_case_trend_and_compare 查看趋势",
            ]
        ),
    )


async def manage_case(
    client: InternalBackendClient,
    *,
    action: str,
    case_id: int | None = None,
    payload: dict[str, Any] | None = None,
    custom_fields: dict[str, Any] | None = None,
    confirm_token: str | None = None,
) -> McpToolResult:
    payload = dict(payload or {})
    if custom_fields is not None:
        payload["custom_fields"] = custom_fields
    if action == "ai_draft":
        require(payload, "ai_draft 需要 payload（至少包含 request 字段）")
        data = await client.request_json(
            "POST", "/cases/ai-draft", json_body=payload
        )
        return McpToolResult(
            summary="已生成 AI 用例草稿（未落库，请人工确认数值/日期后再创建）",
            data={"draft": data},
            web_url=web_url("/cases"),
            hints=["确认草稿后调用 manage_case(action=\"create\") 正式创建用例"],
        )
    if action == "create":
        require(payload, "create 需要 payload（CaseCreate 字段）")
        data = await client.request_json("POST", "/cases", json_body=payload)
        new_id = data.get("id") if isinstance(data, dict) else None
        return McpToolResult(
            summary=f"已创建用例 {data.get('code') if isinstance(data, dict) else ''}",
            data={"case": data},
            web_url=web_url(f"/cases/{new_id}") if new_id else web_url("/cases"),
            resource_links=(
                [resource_ref(f"agent-eval://cases/{new_id}", f"用例 {new_id}")]
                if new_id
                else []
            ),
        )
    if action == "update":
        require(case_id, "update 需要 case_id")
        require(payload, "update 需要 payload（CaseUpdate 字段）")
        data = await client.request_json(
            "PUT", f"/cases/{case_id}", json_body=payload
        )
        return McpToolResult(
            summary=f"已更新用例 {case_id}，系统已自动生成版本快照",
            data={"case": data},
            web_url=web_url(f"/cases/{case_id}"),
        )
    if action == "delete":
        require(case_id, "delete 需要 case_id")
        cid = int(case_id)
        # MCP-03：删除用例不可在界面撤销，必须两阶段确认
        pending = await ensure_confirmed(
            tool_name="manage_case",
            action="delete",
            params={"case_id": cid},
            confirm_token=confirm_token,
            preview_factory=lambda: client.request_json("GET", f"/cases/{cid}"),
            summary=f"删除用例 {cid}（软删除）",
            web_url=web_url(f"/cases/{cid}"),
            hints=["预览为待删除用例的当前内容；确认后再携带 confirm_token 执行"],
        )
        if pending is not None:
            return pending
        data = await client.request_json("DELETE", f"/cases/{cid}")
        return McpToolResult(
            summary=f"已软删除用例 {case_id}",
            data={"result": data},
            web_url=web_url("/cases"),
            hints=["删除为软删除，可通过版本历史或数据库恢复"],
        )
    raise ValueError(f"未知 action: {action}")


async def case_governance(
    client: InternalBackendClient,
    *,
    action: str,
    case_id: int,
    fact_id: str | None = None,
    payload: dict[str, Any] | None = None,
    confirm_token: str | None = None,
) -> McpToolResult:
    body = payload or {}
    if action == "verify_fact":
        require(fact_id, "verify_fact 需要 fact_id")
        data = await client.request_json(
            "POST",
            f"/cases/{case_id}/facts/{fact_id}/verify",
            json_body=body,
        )
        summary = f"已登记用例 {case_id} 事实 {fact_id} 的取证结果"
    elif action == "review":
        data = await client.request_json(
            "POST", f"/cases/{case_id}/review", json_body=body
        )
        summary = f"已提交用例 {case_id} 评审"
    elif action == "freeze":
        data = await client.request_json(
            "POST", f"/cases/{case_id}/freeze", json_body=body
        )
        summary = f"已冻结用例 {case_id} 进数据集"
    elif action == "rollback":
        # R2 FINAL-29：回滚会改写用例当前版本且影响后续执行，必须两阶段确认
        # D-08：签发/消费 confirm token 及查询 revisions 之前先校验 payload.version。
        if not isinstance(payload, dict):
            require(None, "rollback 需要 payload（至少包含正整数 version，>= 1）")
        require(
            payload.get("version"),
            "rollback 需要 payload（至少包含正整数 version，>= 1）",
            min_value=1,
        )
        body = payload
        params = {"case_id": case_id, "action": action, "body": body}
        if not await consume_confirm_token(
            confirm_token, tool_name="manage_case_governance", action=action, params=params
        ):
            preview = await client.request_json(
                "GET", f"/cases/{case_id}/revisions", params={"limit": 10}
            )
            return await issue_confirm_token(
                tool_name="manage_case_governance",
                action=action,
                params=params,
                preview=preview,
                summary=f"回滚用例 {case_id} 到历史版本",
                web_url=web_url(f"/cases/{case_id}"),
                hints=["预览为最近版本历史；确认目标版本无误后再携带 confirm_token 执行"],
            )
        data = await client.request_json(
            "POST", f"/cases/{case_id}/rollback", json_body=body
        )
        summary = f"已回滚用例 {case_id} 到指定版本"
    else:
        raise ValueError(f"未知 action: {action}")
    return McpToolResult(
        summary=summary,
        data={"result": data},
        web_url=web_url(f"/cases/{case_id}"),
    )


async def case_revisions(
    client: InternalBackendClient,
    *,
    case_id: int,
    from_version: int | None = None,
    to_version: int | None = None,
    include_snapshot: bool = False,
) -> McpToolResult:
    if from_version is not None and to_version is not None:
        data = await client.request_json(
            "GET",
            f"/cases/{case_id}/revisions/diff",
            params={"from_version": from_version, "to_version": to_version},
        )
        return McpToolResult(
            summary=f"用例 {case_id} v{from_version} → v{to_version} 字段级 Diff",
            data={"diff": data},
            web_url=web_url(f"/cases/{case_id}"),
        )
    data = await client.request_json(
        "GET",
        f"/cases/{case_id}/revisions",
        params={"include_snapshot": include_snapshot},
    )
    revisions = data if isinstance(data, list) else (data or {}).get("items", [])
    # MCP-14：含版本快照的历史记录可能很大，按字节上限裁剪并显式标记截断
    revisions, truncated = bounded_payload(
        revisions, max_bytes=settings.mcp_raw_max_bytes * 4
    )
    return McpToolResult(
        summary=f"用例 {case_id} 共 {len(data) if isinstance(data, list) else len((data or {}).get('items', []))} 条修改记录",
        data={"items": revisions},
        truncated=truncated,
        web_url=web_url(f"/cases/{case_id}"),
        hints=(
            ["版本历史（含快照）内容过大已被截断，可改用 include_snapshot=False 或分版本读取 Diff"]
            if truncated
            else ["同时传入 from_version 与 to_version 可查看字段级 Diff"]
        ),
    )


async def case_trend_and_compare(
    client: InternalBackendClient,
    *,
    mode: str = "trend",
    case_id: int | None = None,
    run_a: int | None = None,
    run_b: int | None = None,
    status: str | None = None,
    page: int = 1,
    page_size: int = 20,
) -> McpToolResult:
    safe_page, safe_size = page_params(page, page_size, max_page_size=50)
    if mode == "compare":
        require(run_a, "compare 需要 run_a")
        require(run_b, "compare 需要 run_b")
        data = await client.request_json(
            "GET", "/cases/compare/runs", params={"run_a": run_a, "run_b": run_b}
        )
        return McpToolResult(
            summary=f"已完成执行 {run_a} 与 {run_b} 的横向对比",
            data={"compare": data},
            web_url=web_url(f"/trace?execution={run_a}"),
        )
    require(case_id, f"{mode} 需要 case_id")
    if mode == "executions":
        data = await client.request_json(
            "GET",
            f"/cases/{case_id}/executions",
            params={"status": status, "page": safe_page, "page_size": safe_size},
        )
        items = (data or {}).get("items", [])
        total = int((data or {}).get("total", 0))
        return McpToolResult(
            summary=f"用例 {case_id} 共 {total} 条历史执行，本页 {len(items)} 条",
            data={"items": items},
            pagination=pagination(safe_page, safe_size, total),
            web_url=web_url(f"/cases/{case_id}"),
        )
    if mode == "trend":
        data = await client.request_json("GET", f"/cases/{case_id}/trend")
        return McpToolResult(
            summary=f"已返回用例 {case_id} 近 20 次执行趋势",
            data={"trend": data},
            web_url=web_url(f"/cases/{case_id}"),
        )
    raise ValueError(f"未知 mode: {mode}")


async def debug_case_sandbox(
    client: InternalBackendClient,
    *,
    case_id: int,
    environment_id: int | None = None,
    case_snapshot_override: dict[str, Any] | None = None,
    draft: bool = True,
    enable_self_check: bool = False,
) -> McpToolResult:
    payload = {
        "environment_id": environment_id,
        "case_snapshot_override": case_snapshot_override,
        "draft": draft,
        "enable_self_check": enable_self_check,
    }
    data = await client.request_json(
        "POST", f"/cases/{case_id}/debug", json_body=payload
    )
    execution_id = data.get("id") if isinstance(data, dict) else None
    return McpToolResult(
        summary=(
            f"用例 {case_id} 试跑完成，结果 "
            f"{'通过' if (data or {}).get('pass_flag') else '未通过'}"
            f"（draft={draft}）"
        ),
        data={"execution": data},
        web_url=(
            web_url(f"/trace?execution={execution_id}")
            if execution_id
            else web_url(f"/cases/{case_id}")
        ),
        resource_links=(
            [
                resource_ref(
                    f"agent-eval://executions/{execution_id}/trace",
                    f"执行 {execution_id} Trace",
                )
            ]
            if execution_id
            else []
        ),
        hints=[
            "draft=True 时结果为 SANDBOX，不计入统计；确认后可设为 False 做正式调试",
        ],
    )


def _cases_payload_records(
    cases_payload: dict[str, Any] | list[Any] | None,
) -> list[dict[str, Any]]:
    """把导入载荷（items 信封 / 数组 / 单对象）拍平成 Excel 行。"""
    if isinstance(cases_payload, dict):
        items = cases_payload.get("items")
        if items is None:
            items = cases_payload.get("cases")
        if items is None:
            items = [cases_payload] if "code" in cases_payload else []
    elif isinstance(cases_payload, list):
        items = cases_payload
    else:
        items = []
    if not isinstance(items, list):
        return []
    return [dict(item) for item in items if isinstance(item, dict)]


async def import_or_export_cases(
    client: InternalBackendClient,
    *,
    action: str,
    filters: dict[str, Any] | None = None,
    cases_payload: dict[str, Any] | list[Any] | None = None,
    dry_run: bool = False,
    on_conflict: str = "upsert",
    confirm_token: str | None = None,
) -> McpToolResult:
    if action == "export":
        params: dict[str, Any] = {"format": "xlsx"}
        for key in _CASE_FILTER_KEYS:
            if filters and filters.get(key) is not None:
                params[key] = filters[key]
        content = await client.request_bytes("GET", "/cases/export", params=params)
        try:
            field_defs = await client.request_json("GET", "/cases/fields") or []
        except Exception:
            # 兼容未实现字段目录的旧服务端 / 测试桩：忽略自定义列即可。
            field_defs = []
        records = [
            {key: value for key, value in record.items() if key != "__row__"}
            for record in parse_excel(content, field_defs)
        ]
        # MCP-14：导出记录全部进入返回值，必须有字节上限，避免撑爆 Agent 上下文
        items, truncated = bounded_payload(
            records, max_bytes=settings.mcp_raw_max_bytes * 4
        )
        export: dict[str, Any] = {
            "format": "xlsx",
            "case_count": len(records),
            "items": items,
        }
        if truncated:
            export["truncated"] = True
        return McpToolResult(
            summary=f"已导出 {len(records)} 条用例的 Excel 数据" + ("（内容过大已截断）" if truncated else ""),
            data={"export": export},
            truncated=truncated,
            web_url=web_url("/cases"),
            hints=(
                ["导出内容超过返回上限已被截断，请通过 filters 缩小范围或分批导出"]
                if truncated
                else []
            ),
        )
    if action == "import":
        records = _cases_payload_records(cases_payload)
        require(records, "import 需要 cases_payload（Excel 行、用例列表或 items 信封）")
        if not dry_run:
            # MCP-03：正式导入会批量新增 / 覆盖用例，必须两阶段确认（dry_run 预演不需要）
            record_count = len(records)

            async def _import_preview() -> Any:
                return {
                    "record_count": record_count,
                    "on_conflict": on_conflict,
                    "sample_codes": [
                        str(item.get("code") or "") for item in records[:20]
                    ],
                }

            pending = await ensure_confirmed(
                tool_name="import_or_export_cases",
                action="import",
                params={
                    "record_count": record_count,
                    "on_conflict": on_conflict,
                    "records": records,
                },
                confirm_token=confirm_token,
                preview_factory=_import_preview,
                summary=(
                    f"正式导入 {record_count} 条用例"
                    f"（冲突策略 {on_conflict}，会写入当前项目）"
                ),
                web_url=web_url("/cases"),
                hints=["可先以 dry_run=True 预演；确认预览无误后再携带 confirm_token 正式导入"],
            )
            if pending is not None:
                return pending
        try:
            field_defs = await client.request_json("GET", "/cases/fields") or []
        except Exception:
            field_defs = []
        body = await asyncio.to_thread(export_cases_xlsx, records, field_defs)
        data = await client.request_multipart(
            "POST",
            "/cases/import",
            files={
                "file": (
                    "cases.xlsx",
                    body,
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            },
            params={"dry_run": dry_run, "on_conflict": on_conflict},
        )
        mode = "预演" if dry_run else "正式"
        return McpToolResult(
            summary=(
                f"{mode}导入完成：新增 {data.get('created', 0)} / "
                f"更新 {data.get('updated', 0)} / 跳过 {data.get('skipped', 0)} / "
                f"失败 {data.get('failed', 0)}"
            ),
            data={"import": data},
            web_url=web_url("/cases"),
            hints=[
                "建议先用 dry_run=True 预演，确认错误列表后再正式导入",
            ],
        )
    raise ValueError(f"未知 action: {action}")


def register(mcp: FastMCP, client: InternalBackendClient) -> None:
    @mcp.tool(name="search_cases", title="检索测试用例", annotations=_READ)
    async def search_cases_tool(
        keyword: str | None = None,
        case_type: str | None = None,
        status: str | None = None,
        grading_mode: str | None = None,
        review_status: str | None = None,
        tag: str | None = None,
        environment_id: int | None = None,
        exec_status: str | None = None,
        case_tier: str | None = None,
        priority: str | None = None,
        exec_env_id: int | None = None,
        lucky_pass_only: bool = False,
        custom_filters: str | None = None,
        page: int = 1,
        page_size: int = 20,
        project_id: int | None = None,
        project_code: str | None = None,
    ) -> McpToolResult:
        """支持多条件与分页检索用例，返回紧凑用例摘要；tag 与 keyword 均支持标签模糊匹配及分号多词 OR 筛选。"""
        async def _run() -> McpToolResult:
            async with project_scope(project_id, project_code):
                return await search_cases(
                    client,
                    keyword=keyword,
                    case_type=case_type,
                    status=status,
                    grading_mode=grading_mode,
                    review_status=review_status,
                    tag=tag,
                    environment_id=environment_id,
                    exec_status=exec_status,
                    case_tier=case_tier,
                    priority=priority,
                    exec_env_id=exec_env_id,
                    lucky_pass_only=lucky_pass_only,
                    custom_filters=custom_filters,
                    page=page,
                    page_size=page_size,
                )

        return await guarded(_run, summary="检索用例")

    @mcp.tool(name="get_case_detail", title="查看用例详情与事实", annotations=_READ)
    async def get_case_detail(
        case_id: int,
        include_facts: bool = True,
        project_id: int | None = None,
        project_code: str | None = None,
    ) -> McpToolResult:
        """返回完整配置、事实取证进度与 Web 直达链接。"""
        async def _run() -> McpToolResult:
            async with project_scope(project_id, project_code):
                return await case_detail(
                    client, case_id=case_id, include_facts=include_facts
                )

        return await guarded(_run, summary="获取用例详情")

    @mcp.tool(name="manage_case", title="用例增删改与 AI 起草", annotations=_WRITE)
    async def manage_case_tool(
        action: Literal["ai_draft", "create", "update", "delete"],
        case_id: int | None = None,
        payload: dict[str, Any] | None = None,
        custom_fields: dict[str, Any] | None = None,
        confirm_token: str | None = None,
        project_id: int | None = None,
        project_code: str | None = None,
    ) -> McpToolResult:
        """覆盖 AI 草稿（不落库）、新建、编辑（自动版本快照）与软删除。

        ``action="delete"`` 为两阶段确认：首次调用只返回用例快照与 ``confirm_token``，
        需在 120 秒内携带相同参数与 ``confirm_token`` 再次调用才真正删除。
        """
        async def _run() -> McpToolResult:
            async with project_scope(project_id, project_code):
                return await manage_case(
                    client,
                    action=action,
                    case_id=case_id,
                    payload=payload,
                    custom_fields=custom_fields,
                    confirm_token=confirm_token,
                )

        return await guarded(_run, summary="用例操作")

    @mcp.tool(
        name="manage_case_governance",
        title="用例取证、评审、冻结与回滚",
        annotations=_WRITE,
    )
    async def manage_case_governance(
        action: Literal["verify_fact", "review", "freeze", "rollback"],
        case_id: int,
        fact_id: str | None = None,
        payload: dict[str, Any] | None = None,
        confirm_token: str | None = None,
        project_id: int | None = None,
        project_code: str | None = None,
    ) -> McpToolResult:
        """覆盖事实取证登记、评审、冻结进数据集与回滚历史版本。

        ``rollback`` 为两阶段确认：首次调用只返回版本历史与 ``confirm_token``，
        需在 120 秒内携带相同参数与 ``confirm_token`` 再次调用才真正回滚。
        """
        async def _run() -> McpToolResult:
            async with project_scope(project_id, project_code):
                return await case_governance(
                    client,
                    action=action,
                    case_id=case_id,
                    fact_id=fact_id,
                    payload=payload,
                    confirm_token=confirm_token,
                )

        return await guarded(_run, summary="用例治理操作")

    @mcp.tool(
        name="get_case_revisions", title="用例版本历史与 Diff", annotations=_READ
    )
    async def get_case_revisions(
        case_id: int,
        from_version: int | None = None,
        to_version: int | None = None,
        include_snapshot: bool = False,
        project_id: int | None = None,
        project_code: str | None = None,
    ) -> McpToolResult:
        """传两版本号时返回字段级 Diff，否则返回修改记录。"""

        async def _run() -> McpToolResult:
            async with project_scope(project_id, project_code):
                return await case_revisions(
                    client,
                    case_id=case_id,
                    from_version=from_version,
                    to_version=to_version,
                    include_snapshot=include_snapshot,
                )

        return await guarded(_run, summary="获取用例版本历史")

    @mcp.tool(
        name="get_case_trend_and_compare",
        title="用例趋势、历史执行与 Run 对比",
        annotations=_READ,
    )
    async def get_case_trend_and_compare(
        mode: Literal["trend", "executions", "compare"] = "trend",
        case_id: int | None = None,
        run_a: int | None = None,
        run_b: int | None = None,
        status: str | None = None,
        page: int = 1,
        page_size: int = 20,
        project_id: int | None = None,
        project_code: str | None = None,
    ) -> McpToolResult:
        """覆盖近 20 次趋势、分页执行历史与任意两次 Run 对比。"""

        async def _run() -> McpToolResult:
            async with project_scope(project_id, project_code):
                return await case_trend_and_compare(
                    client,
                    mode=mode,
                    case_id=case_id,
                    run_a=run_a,
                    run_b=run_b,
                    status=status,
                    page=page,
                    page_size=page_size,
                )

        return await guarded(_run, summary="获取用例趋势/对比")

    @mcp.tool(
        name="debug_case_sandbox",
        title="单条用例调试 / 沙盒试跑",
        annotations=_SANDBOX,
    )
    async def debug_case_sandbox_tool(
        case_id: int,
        environment_id: int | None = None,
        case_snapshot_override: dict[str, Any] | None = None,
        draft: bool = True,
        enable_self_check: bool = False,
        project_id: int | None = None,
        project_code: str | None = None,
    ) -> McpToolResult:
        """支持覆盖字段试跑；默认 draft=True（SANDBOX）不污染统计。"""

        async def _run() -> McpToolResult:
            async with project_scope(project_id, project_code):
                return await debug_case_sandbox(
                    client,
                    case_id=case_id,
                    environment_id=environment_id,
                    case_snapshot_override=case_snapshot_override,
                    draft=draft,
                    enable_self_check=enable_self_check,
                )

        return await guarded(_run, summary="用例试跑")

    @mcp.tool(
        name="import_or_export_cases",
        title="用例 Excel 批量导入导出",
        annotations=ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=False,
            openWorldHint=False,
        ),
    )
    async def import_or_export_cases_tool(
        action: Literal["export", "import"],
        filters: dict[str, Any] | None = None,
        cases_payload: dict[str, Any] | list[Any] | None = None,
        dry_run: bool = False,
        on_conflict: Literal["upsert", "skip", "error"] = "upsert",
        confirm_token: str | None = None,
        project_id: int | None = None,
        project_code: str | None = None,
    ) -> McpToolResult:
        """支持导出 Excel 数据与预演/正式批量导入。

        ``action="import"`` 且 ``dry_run=False`` 的正式导入为两阶段确认：首次调用只返回
        导入规模预览与 ``confirm_token``，需在 120 秒内携带相同参数与 ``confirm_token`` 再次调用才执行。
        """

        async def _run() -> McpToolResult:
            async with project_scope(project_id, project_code):
                return await import_or_export_cases(
                    client,
                    action=action,
                    filters=filters,
                    cases_payload=cases_payload,
                    dry_run=dry_run,
                    on_conflict=on_conflict,
                    confirm_token=confirm_token,
                )

        return await guarded(_run, summary="用例导入导出")
