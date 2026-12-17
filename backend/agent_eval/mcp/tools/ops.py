"""域 6：业务口径、候选池、取数资产与判分器自检（4 个工具）。"""

from __future__ import annotations

from typing import Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from agent_eval.mcp.client import InternalBackendClient
from agent_eval.mcp.confirm import ensure_confirmed
from agent_eval.mcp.formatter import mask_payload, pagination, resource_ref, web_url
from agent_eval.mcp.schemas import McpToolResult
from agent_eval.mcp.tools import guarded, page_params, project_scope, require

_MANAGE = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=True,
    idempotentHint=False,
    openWorldHint=True,
)
_BENIGN = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=False,
    openWorldHint=True,
)


async def manage_caliber(
    client: InternalBackendClient,
    *,
    action: str,
    caliber_id: int | None = None,
    payload: dict[str, Any] | None = None,
    keyword: str | None = None,
    page: int = 1,
    page_size: int = 20,
    confirm_token: str | None = None,
) -> McpToolResult:
    if action in {"impact", "fork", "publish_to_domain", "sync"}:
        from agent_eval.mcp.tools.infra import _l2_action

        cid = int(require(caliber_id, f"{action} 需要 caliber_id"))
        return await _l2_action(
            client, base_path="/calibers", asset_id=cid, action=action, payload=payload,
            confirm_token=confirm_token, tool_name="manage_caliber",
        )
    if action == "list":
        safe_page, safe_size = page_params(page, page_size, max_page_size=50)
        data = await client.request_json(
            "GET",
            "/calibers",
            params={"keyword": keyword, "page": safe_page, "page_size": safe_size},
        )
        items = (data or {}).get("items", [])
        total = int((data or {}).get("total", 0))
        return McpToolResult(
            summary=f"共 {total} 条业务口径，本页 {len(items)} 条",
            data={"items": items},
            pagination=pagination(safe_page, safe_size, total),
            web_url=web_url("/ops"),
        )
    if action == "get":
        require(caliber_id, "get 需要 caliber_id")
        data = await client.request_json("GET", f"/calibers/{caliber_id}")
        return McpToolResult(
            summary=f"口径 {data.get('key')} 详情",
            data={"caliber": data},
            web_url=web_url("/ops"),
        )
    if action == "create":
        require(payload, "create 需要 payload（CaliberCreate 字段）")
        data = await client.request_json("POST", "/calibers", json_body=payload)
        return McpToolResult(
            summary=f"已新增口径 {data.get('key')}",
            data={"caliber": data},
            web_url=web_url("/ops"),
        )
    if action == "update":
        require(caliber_id, "update 需要 caliber_id")
        require(payload, "update 需要 payload（CaliberUpdate 字段）")
        data = await client.request_json(
            "PUT", f"/calibers/{caliber_id}", json_body=payload
        )
        return McpToolResult(
            summary=f"已更新口径 {caliber_id}",
            data={"caliber": data},
            web_url=web_url("/ops"),
        )
    if action == "delete":
        require(caliber_id, "delete 需要 caliber_id")
        # AUDIT-031：删除口径不可撤销，必须两阶段确认
        pending = await ensure_confirmed(
            tool_name="manage_caliber",
            action=action,
            params={"caliber_id": int(caliber_id)},
            confirm_token=confirm_token,
            preview_factory=lambda: client.request_json("GET", f"/calibers/{caliber_id}"),
            summary=f"删除口径 {caliber_id}（不可撤销）",
            web_url=web_url("/ops"),
        )
        if pending is not None:
            return pending
        data = await client.request_json("DELETE", f"/calibers/{caliber_id}")
        return McpToolResult(
            summary=f"已删除口径 {caliber_id}",
            data={"result": data},
            web_url=web_url("/ops"),
        )
    raise ValueError(f"未知 action: {action}")


async def manage_candidate(
    client: InternalBackendClient,
    *,
    action: str,
    candidate_id: int | None = None,
    payload: dict[str, Any] | None = None,
    status: str | None = None,
    page: int = 1,
    page_size: int = 20,
    confirm_token: str | None = None,
) -> McpToolResult:
    if action in {"reject", "transfer_to_dev", "promote"}:
        # MCP-03：拒绝、转正、跨空间转交都会改变候选池与下游用例，必须两阶段确认
        cid = int(require(candidate_id, f"{action} 需要 candidate_id"))
        summary_by_action = {
            "reject": f"拒绝候选用例 {cid}（不可撤销）",
            "transfer_to_dev": f"将候选用例 {cid} 转交开发审批（跨空间流转）",
            "promote": f"将候选用例 {cid} 转正为测试用例（写入当前项目）",
        }
        pending = await ensure_confirmed(
            tool_name="manage_candidate",
            action=action,
            params={"candidate_id": cid, "payload": payload or {}},
            confirm_token=confirm_token,
            preview_factory=lambda: client.request_json("GET", f"/candidates/{cid}"),
            summary=summary_by_action[action],
            web_url=web_url("/cases"),
        )
        if pending is not None:
            return pending
    if action == "list":
        safe_page, safe_size = page_params(page, page_size, max_page_size=50)
        data = await client.request_json(
            "GET",
            "/candidates",
            params={
                "status": status,
                "keyword": (payload or {}).get("keyword"),
                "source": (payload or {}).get("source"),
                "page": safe_page,
                "page_size": safe_size,
            },
        )
        items = (data or {}).get("items", [])
        total = int((data or {}).get("total", 0))
        return McpToolResult(
            summary=f"共 {total} 条候选用例，本页 {len(items)} 条",
            data={"items": items},
            pagination=pagination(safe_page, safe_size, total),
            web_url=web_url("/cases"),
        )
    if action == "get":
        require(candidate_id, "get 需要 candidate_id")
        data = await client.request_json("GET", f"/candidates/{candidate_id}")
        return McpToolResult(
            summary=f"候选 {candidate_id} 详情",
            data={"candidate": data},
            web_url=web_url("/cases"),
        )
    if action == "create":
        require(payload, "create 需要 payload（CandidateCreate 字段）")
        data = await client.request_json("POST", "/candidates", json_body=payload)
        return McpToolResult(
            summary=f"已登记候选用例 {data.get('id')}",
            data={"candidate": data},
            web_url=web_url("/cases"),
        )
    if action == "triage":
        require(candidate_id, "triage 需要 candidate_id")
        require(payload, "triage 需要 payload（status / note / draft）")
        data = await client.request_json(
            "PATCH", f"/candidates/{candidate_id}", json_body=payload
        )
        return McpToolResult(
            summary=f"已分诊候选 {candidate_id}",
            data={"candidate": data},
            web_url=web_url("/cases"),
        )
    if action == "reject":
        require(candidate_id, "reject 需要 candidate_id")
        note = (payload or {}).get("note")
        data = await client.request_json(
            "POST", f"/candidates/{candidate_id}/reject", params={"note": note}
        )
        return McpToolResult(
            summary=f"已拒绝候选 {candidate_id}",
            data={"candidate": data},
            web_url=web_url("/cases"),
        )
    if action == "transfer_to_dev":
        require(candidate_id, "transfer_to_dev 需要 candidate_id")
        # D6-01：`/case-flow/candidates/{id}/transfer-to-dev` 从未注册为 REST 路由；
        # 候选转交统一走 ApprovalService（kind=CASE_TRANSFER + candidate_id），由开发审批后合入。
        body: dict[str, Any] = {"kind": "CASE_TRANSFER", "candidate_id": int(candidate_id)}
        note = (payload or {}).get("note")
        if note:
            body["note"] = str(note)
        data = await client.request_json("POST", "/approvals", json_body=body)
        return McpToolResult(
            summary=f"候选 {candidate_id} 已提交开发审批（CASE_TRANSFER）",
            data={"approval": data},
            web_url=web_url("/approvals"),
            hints=["开发审批通过后候选池会自动转正；审批仍仅限 Web 人工操作"],
        )
    if action == "promote":
        require(candidate_id, "promote 需要 candidate_id")
        data = await client.request_json(
            "POST", f"/candidates/{candidate_id}/promote", json_body=payload or {}
        )
        return McpToolResult(
            summary=f"候选 {candidate_id} 已转正为测试用例",
            data={"promoted": data},
            web_url=web_url("/cases"),
            resource_links=(
                [
                    resource_ref(
                        f"agent-eval://cases/{data.get('case_id')}",
                        f"用例 {data.get('case_id')}",
                    )
                ]
                if isinstance(data, dict) and data.get("case_id")
                else []
            ),
        )
    raise ValueError(f"未知 action: {action}")


async def capability_and_datasource(
    client: InternalBackendClient,
    *,
    action: str,
    source_id: int | None = None,
    capability_id: int | None = None,
    case_id: int | None = None,
    environment_id: int | None = None,
    payload: dict[str, Any] | None = None,
    keyword: str | None = None,
    status: str | None = None,
    is_active: bool | None = None,
    page: int = 1,
    page_size: int = 20,
    confirm_token: str | None = None,
) -> McpToolResult:
    # D6-03：deprecate 已在 Literal 与 _l2_action 中声明 / 实现，必须进入路由集合
    if action in {"impact", "fork", "publish_to_domain", "sync", "deprecate"}:
        from agent_eval.mcp.tools.infra import _l2_action

        if source_id is not None:
            if action in {"publish_to_domain", "sync"}:
                raise ValueError(
                    "ARCH-009：DataSource 已裁撤向上发布 / 同步上游，"
                    "仅保留 impact / fork / deprecate；资产发布请走 manage_approvals"
                )
            return await _l2_action(
                client,
                base_path="/data-sources",
                asset_id=int(source_id),
                action=action,
                payload=payload,
                confirm_token=confirm_token,
                tool_name="manage_capability_and_datasource",
            )
        cid = int(require(capability_id, "需要 source_id 或 capability_id"))
        return await _l2_action(
            client,
            base_path="/capabilities",
            asset_id=cid,
            action=action,
            payload=payload,
            confirm_token=confirm_token,
            tool_name="manage_capability_and_datasource",
        )
    safe_page, safe_size = page_params(page, page_size, max_page_size=50)
    if action == "list_sources":
        data = await client.request_json(
            "GET",
            "/data-sources",
            params={
                "kind": (payload or {}).get("kind"),
                "is_active": is_active,
                "page": safe_page,
                "page_size": safe_size,
            },
        )
        items = [mask_payload(item) for item in (data or {}).get("items", [])]
        total = int((data or {}).get("total", 0))
        return McpToolResult(
            summary=f"共 {total} 个数据源，本页 {len(items)} 个",
            data={"items": items},
            pagination=pagination(safe_page, safe_size, total),
            web_url=web_url("/ops"),
        )
    if action == "get_source":
        require(source_id, "get_source 需要 source_id")
        data = await client.request_json("GET", f"/data-sources/{source_id}")
        return McpToolResult(
            summary=f"数据源 {data.get('code')} 详情",
            data={"source": mask_payload(data)},
            web_url=web_url("/ops"),
        )
    if action == "create_source":
        require(payload, "create_source 需要 payload（DataSourceCreate 字段）")
        data = await client.request_json("POST", "/data-sources", json_body=payload)
        return McpToolResult(
            summary=f"已创建数据源 {data.get('code')}",
            data={"source": mask_payload(data)},
            web_url=web_url("/ops"),
        )
    if action == "update_source":
        require(source_id, "update_source 需要 source_id")
        require(payload, "update_source 需要 payload（DataSourceUpdate 字段）")
        data = await client.request_json(
            "PUT", f"/data-sources/{source_id}", json_body=payload
        )
        return McpToolResult(
            summary=f"已更新数据源 {source_id}",
            data={"source": mask_payload(data)},
            web_url=web_url("/ops"),
        )
    if action == "delete_source":
        require(source_id, "delete_source 需要 source_id")
        # AUDIT-031：停用 / 删除数据源影响取数链路，必须两阶段确认
        pending = await ensure_confirmed(
            tool_name="manage_capability_and_datasource",
            action=action,
            params={"source_id": int(source_id)},
            confirm_token=confirm_token,
            preview_factory=lambda: client.request_json("GET", f"/data-sources/{source_id}"),
            summary=f"停用数据源 {source_id}",
            web_url=web_url("/ops"),
        )
        if pending is not None:
            return pending
        data = await client.request_json("DELETE", f"/data-sources/{source_id}")
        return McpToolResult(
            summary=f"已停用数据源 {source_id}",
            data={"result": data},
            web_url=web_url("/ops"),
        )
    if action == "probe_source":
        require(source_id, "probe_source 需要 source_id")
        data = await client.request_json(
            "POST",
            f"/data-sources/{source_id}/probe",
            json_body={"environment_id": environment_id},
        )
        return McpToolResult(
            summary=f"数据源 {source_id} 探活完成",
            data={"probe": data},
            web_url=web_url("/ops"),
        )
    if action == "list_capabilities":
        data = await client.request_json(
            "GET",
            "/capabilities",
            params={
                "status": status,
                "is_active": is_active,
                "keyword": keyword,
                "page": safe_page,
                "page_size": safe_size,
            },
        )
        items = (data or {}).get("items", [])
        total = int((data or {}).get("total", 0))
        return McpToolResult(
            summary=f"共 {total} 个取数能力，本页 {len(items)} 个",
            data={"items": items},
            pagination=pagination(safe_page, safe_size, total),
            web_url=web_url("/ops"),
        )
    if action == "get_capability":
        require(capability_id, "get_capability 需要 capability_id")
        data = await client.request_json("GET", f"/capabilities/{capability_id}")
        return McpToolResult(
            summary=f"取数能力 {data.get('key')} 详情",
            data={"capability": data},
            web_url=web_url("/ops"),
        )
    if action == "create_capability":
        require(payload, "create_capability 需要 payload（CapabilityCreate 字段）")
        data = await client.request_json("POST", "/capabilities", json_body=payload)
        return McpToolResult(
            summary=f"已创建取数能力 {data.get('key')}",
            data={"capability": data},
            web_url=web_url("/ops"),
        )
    if action == "update_capability":
        require(capability_id, "update_capability 需要 capability_id")
        require(payload, "update_capability 需要 payload（CapabilityUpdate 字段）")
        data = await client.request_json(
            "PUT", f"/capabilities/{capability_id}", json_body=payload
        )
        return McpToolResult(
            summary=f"已更新取数能力 {capability_id}",
            data={"capability": data},
            web_url=web_url("/ops"),
        )
    if action == "delete_capability":
        require(capability_id, "delete_capability 需要 capability_id")
        # AUDIT-031：停用 / 删除取数能力影响取数链路，必须两阶段确认
        pending = await ensure_confirmed(
            tool_name="manage_capability_and_datasource",
            action=action,
            params={"capability_id": int(capability_id)},
            confirm_token=confirm_token,
            preview_factory=lambda: client.request_json("GET", f"/capabilities/{capability_id}"),
            summary=f"停用取数能力 {capability_id}",
            web_url=web_url("/ops"),
        )
        if pending is not None:
            return pending
        data = await client.request_json(
            "DELETE", f"/capabilities/{capability_id}"
        )
        return McpToolResult(
            summary=f"已停用取数能力 {capability_id}",
            data={"result": data},
            web_url=web_url("/ops"),
        )
    if action == "execute_evidence":
        require(capability_id, "execute_evidence 需要 capability_id")
        require(payload, "execute_evidence 需要 payload（至少包含 case_id/params/context）")
        body = dict(payload)
        if environment_id is not None:
            body["environment_id"] = environment_id
        data = await client.request_json(
            "POST", f"/capabilities/{capability_id}/evidence", json_body=body
        )
        return McpToolResult(
            summary=f"取数能力 {capability_id} 已执行取证并生成 GoldQuery",
            data={"evidence": data},
            web_url=web_url("/ops"),
            hints=["可将取证结果回填到用例事实，再用 manage_case_governance 登记"],
        )
    if action == "list_gold_queries":
        data = await client.request_json(
            "GET",
            "/gold-queries",
            params={
                "case_id": case_id,
                "capability_id": capability_id,
                "page": safe_page,
                "page_size": safe_size,
            },
        )
        items = (data or {}).get("items", [])
        total = int((data or {}).get("total", 0))
        return McpToolResult(
            summary=f"共 {total} 条查询取证记录，本页 {len(items)} 条",
            data={"items": items},
            pagination=pagination(safe_page, safe_size, total),
            web_url=web_url("/ops"),
        )
    raise ValueError(f"未知 action: {action}")


async def manage_grader(
    client: InternalBackendClient,
    *,
    action: str,
    payload: dict[str, Any] | None = None,
    page: int = 1,
    page_size: int = 20,
) -> McpToolResult:
    if action == "list_mutants":
        data = await client.request_json("GET", "/grader/mutants")
        mutants = (data or {}).get("mutants", []) if isinstance(data, dict) else data
        return McpToolResult(
            summary=f"内置变异集共 {len(mutants or [])} 个样本",
            data={"mutants": mutants},
            web_url=web_url("/ops"),
        )
    if action == "run_eval":
        data = await client.request_json(
            "POST", "/grader/evals/run", json_body=payload or {}
        )
        return McpToolResult(
            summary=(
                f"判分器自检完成：检出 {data.get('detected', 0)}/{data.get('total', 0)}，"
                f"误杀 {data.get('false_kills', 0)}"
            ),
            data={"eval": data},
            web_url=web_url("/ops"),
        )
    if action == "list_evals":
        safe_page, safe_size = page_params(page, page_size, max_page_size=50)
        data = await client.request_json(
            "GET",
            "/grader/evals",
            params={
                "grader_version": (payload or {}).get("grader_version"),
                "page": safe_page,
                "page_size": safe_size,
            },
        )
        items = (data or {}).get("items", [])
        total = int((data or {}).get("total", 0))
        return McpToolResult(
            summary=f"共 {total} 条判分器自检历史，本页 {len(items)} 条",
            data={"items": items},
            pagination=pagination(safe_page, safe_size, total),
            web_url=web_url("/ops"),
        )
    raise ValueError(f"未知 action: {action}")


def register(mcp: FastMCP, client: InternalBackendClient) -> None:
    @mcp.tool(name="manage_caliber", title="业务口径字典管理", annotations=_MANAGE)
    async def manage_caliber_tool(
        action: Literal[
            "list",
            "get",
            "create",
            "update",
            "delete",
            "impact",
            "fork",
            "publish_to_domain",
            "sync",
        ],
        caliber_id: int | None = None,
        payload: dict[str, Any] | None = None,
        keyword: str | None = None,
        page: int = 1,
        page_size: int = 20,
        project_id: int | None = None,
        project_code: str | None = None,
        confirm_token: str | None = None,
    ) -> McpToolResult:
        """完整增删改查业务口径字典；``delete`` 为两阶段确认。"""
        async def _run() -> McpToolResult:
            async with project_scope(project_id, project_code):
                return await manage_caliber(
                    client,
                    action=action,
                    caliber_id=caliber_id,
                    payload=payload,
                    keyword=keyword,
                    page=page,
                    page_size=page_size,
                    confirm_token=confirm_token,
                )

        return await guarded(_run, summary="口径管理操作")

    @mcp.tool(
        name="manage_candidate", title="候选用例池分诊与转正", annotations=_BENIGN
    )
    async def manage_candidate_tool(
        action: Literal[
            "list", "get", "create", "triage", "reject", "promote", "transfer_to_dev"
        ],
        candidate_id: int | None = None,
        payload: dict[str, Any] | None = None,
        status: str | None = None,
        page: int = 1,
        page_size: int = 20,
        confirm_token: str | None = None,
        project_id: int | None = None,
        project_code: str | None = None,
    ) -> McpToolResult:
        """支持登记候选、分诊、拒绝与一键转正为测试用例。

        ``reject`` / ``transfer_to_dev`` / ``promote`` 为两阶段确认：首次调用只返回候选快照与
        ``confirm_token``，需在 120 秒内携带相同参数与 ``confirm_token`` 再次调用才执行。
        """

        async def _run() -> McpToolResult:
            async with project_scope(project_id, project_code):
                return await manage_candidate(
                    client,
                    action=action,
                    candidate_id=candidate_id,
                    payload=payload,
                    status=status,
                    page=page,
                    page_size=page_size,
                    confirm_token=confirm_token,
                )

        return await guarded(_run, summary="候选池操作")

    @mcp.tool(
        name="manage_capability_and_datasource",
        title="数据源、取数能力与取证记录",
        annotations=_MANAGE,
    )
    async def manage_capability_and_datasource(
        action: Literal[
            "list_sources",
            "get_source",
            "create_source",
            "update_source",
            "delete_source",
            "probe_source",
            "list_capabilities",
            "get_capability",
            "create_capability",
            "update_capability",
            "delete_capability",
            "execute_evidence",
            "list_gold_queries",
            "impact",
            "fork",
            "deprecate",
        ],
        source_id: int | None = None,
        capability_id: int | None = None,
        case_id: int | None = None,
        environment_id: int | None = None,
        payload: dict[str, Any] | None = None,
        keyword: str | None = None,
        status: str | None = None,
        is_active: bool | None = None,
        page: int = 1,
        page_size: int = 20,
        project_id: int | None = None,
        project_code: str | None = None,
        confirm_token: str | None = None,
    ) -> McpToolResult:
        """覆盖数据源探活/管理、取数能力管理、执行取证与查询取证记录。

        ``delete_source`` / ``delete_capability`` 为两阶段确认。
        """
        async def _run() -> McpToolResult:
            async with project_scope(project_id, project_code):
                return await capability_and_datasource(
                    client,
                    action=action,
                    source_id=source_id,
                    capability_id=capability_id,
                    case_id=case_id,
                    environment_id=environment_id,
                    payload=payload,
                    keyword=keyword,
                    status=status,
                    is_active=is_active,
                    page=page,
                    page_size=page_size,
                    confirm_token=confirm_token,
                )

        return await guarded(_run, summary="数据源/取数能力操作")

    @mcp.tool(
        name="manage_grader", title="判分器变异集与自检", annotations=_BENIGN
    )
    async def manage_grader_tool(
        action: Literal["list_mutants", "run_eval", "list_evals"],
        payload: dict[str, Any] | None = None,
        page: int = 1,
        page_size: int = 20,
        project_id: int | None = None,
        project_code: str | None = None,
    ) -> McpToolResult:
        """查看内置变异样本、运行判分器自检并查看历史检出/误杀率。"""

        async def _run() -> McpToolResult:
            async with project_scope(project_id, project_code):
                return await manage_grader(
                    client,
                    action=action,
                    payload=payload,
                    page=page,
                    page_size=page_size,
                )

        return await guarded(_run, summary="判分器自检操作")
