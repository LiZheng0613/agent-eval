"""域 5：被测环境、模型注册与 Prompt 资产（4 个工具）。"""

from __future__ import annotations

from typing import Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from agent_eval.mcp.client import InternalBackendClient
from agent_eval.mcp.confirm import ensure_confirmed
from agent_eval.mcp.formatter import mask_payload, pagination, web_url
from agent_eval.mcp.schemas import McpToolResult
from agent_eval.mcp.tools import (
    guarded,
    page_params,
    project_scope,
    require,
    unmask_confirmation,
    unmask_required,
)

_MANAGE = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=True,
    idempotentHint=False,
    openWorldHint=True,
)


def _maybe_mask(data: Any, mask_secrets: bool) -> Any:
    return mask_payload(data, mask=mask_secrets)


async def _l2_action(
    client: InternalBackendClient,
    *,
    base_path: str,
    asset_id: int,
    action: str,
    payload: dict[str, Any] | None = None,
    confirm_token: str | None = None,
    tool_name: str = "manage_prompt",
    skip_confirm: bool = False,
) -> McpToolResult:
    """L2 资产跨阶段协作动作统一路由（ARCH-001 §4.2 / ARCH-007 §6.3）。

    MCP-03：``publish_to_domain``（发布后同域全部项目可见）与 ``deprecate``（软废弃）
    影响面超出当前项目，必须两阶段确认，预览为资产的跨阶段影响面。

    ``skip_confirm=True`` 仅用于调用方已完成“发布 + 关闭掩码”合并确认的场景
    （A4-01），避免再次消费同一 confirm_token 造成双确认互消死循环。
    """
    if action in {"publish_to_domain", "deprecate"} and not skip_confirm:
        aid = int(asset_id)
        pending = await ensure_confirmed(
            tool_name=tool_name,
            action=f"l2_{action}",
            params={"base_path": base_path, "asset_id": aid, "payload": payload or {}},
            confirm_token=confirm_token,
            preview_factory=lambda: client.request_json("GET", f"{base_path}/{aid}/impact"),
            summary=(
                f"将资产 #{aid} 发布为业务域共享（同域全部项目可见）"
                if action == "publish_to_domain"
                else f"软废弃资产 #{aid}（引用方将无法再使用）"
            ),
        )
        if pending is not None:
            return pending
    if action == "impact":
        data = await client.request_json("GET", f"{base_path}/{asset_id}/impact")
        return McpToolResult(
            summary=f"已返回资产 #{asset_id} 的跨阶段影响面预检",
            data=data if isinstance(data, dict) else {"impact": data},
        )
    if action == "fork":
        data = await client.request_json(
            "POST", f"{base_path}/{asset_id}/fork", json_body=dict(payload or {})
        )
        return McpToolResult(summary=f"已 Fork 资产 #{asset_id} 到当前阶段", data=data)
    if action == "publish_to_domain":
        data = await client.request_json(
            "POST",
            f"{base_path}/{asset_id}/publish-to-domain",
            json_body=dict(payload or {}),
        )
        return McpToolResult(summary=f"已发布资产 #{asset_id} 至业务域共享", data=data)
    if action == "sync":
        data = await client.request_json(
            "POST", f"{base_path}/{asset_id}/sync-upstream"
        )
        return McpToolResult(summary=f"已吸收资产 #{asset_id} 的上游最新版本", data=data)
    if action == "deprecate":
        data = await client.request_json(
            "POST", f"{base_path}/{asset_id}/deprecate"
        )
        return McpToolResult(summary=f"已软废弃资产 #{asset_id}", data=data)
    raise ValueError(f"未知的 L2 协作动作: {action}")


async def manage_environment(
    client: InternalBackendClient,
    *,
    action: str,
    env_id: int | None = None,
    payload: dict[str, Any] | None = None,
    keyword: str | None = None,
    is_active: bool | None = None,
    mask_secrets: bool = True,
    page: int = 1,
    page_size: int = 20,
    confirm_token: str | None = None,
) -> McpToolResult:
    unmask_confirmed = False
    # D-08：把 update / fork 的必填与正整数校验提前到 unmask 两阶段确认之前，
    # 避免无效请求先签发/消耗一次性确认票据，确认后才返回 422。
    # 已携带 confirm_token 的二次调用先交给 ensure_confirmed 校验票据绑定，
    # 保证篡改入参仍按票据失配重新发起确认（而非绕过确认流程）。
    if not confirm_token and action == "update":
        require(env_id, "update 需要正整数 env_id（>= 1）", min_value=1)
        require(payload, "update 需要 payload（EnvironmentUpdate 字段）")
    elif not confirm_token and action == "fork":
        require(env_id, "fork 需要正整数 env_id（>= 1）", min_value=1)
        fork_payload = dict(payload or {})
        require(fork_payload.get("code"), "fork 需要 payload.code（新环境编码，最长 64）")
        require(fork_payload.get("name"), "fork 需要 payload.name（新环境名称，最长 128）")
    if unmask_required(mask_secrets, action):
        if action == "publish_to_domain":
            # R5-A03：发布动作本身已有两阶段确认；mask_secrets=False 时合并为一次
            # 带 mask_secrets 绑定的发布+明文回显确认，避免与 unmask 票据叠加消费。
            require(env_id, "publish_to_domain 需要 env_id")
            eid = int(env_id)

            async def _publish_unmask_preview() -> Any:
                usage = await client.request_json("GET", f"/environments/{eid}/usage")
                return {
                    "mask_secrets": False,
                    "target": {"action": action, "env_id": eid},
                    "usage": usage,
                    "warning": "确认后返回的密钥 / 凭据为明文，将直接进入外部模型上下文",
                }

            pending = await ensure_confirmed(
                tool_name="manage_environment",
                action="publish_to_domain",
                params={"env_id": eid, "mask_secrets": False, "unmask": True},
                confirm_token=confirm_token,
                preview_factory=_publish_unmask_preview,
                summary=(
                    f"将环境 {eid} 发布为业务域共享脱敏协议模板，并关闭敏感信息掩码"
                    "（密钥 / 凭据将以明文返回给外部模型）"
                ),
                web_url=web_url("/settings"),
                hints=[
                    "预览为该环境当前的引用影响面",
                    "如只需发布协议模板，请保持 mask_secrets=True（默认掩码）",
                ],
            )
            if pending is not None:
                return pending
            unmask_confirmed = True
        else:
            # MCP-08：关闭脱敏必须两阶段确认（门禁放在实现函数内，任何调用路径都无法绕过）
            # R3-A15：完整动作参数纳入确认指纹，杜绝 stage1 后篡改 payload 复用票据。
            pending = await unmask_confirmation(
                tool_name="manage_environment",
                confirm_token=confirm_token,
                target={"action": action, "env_id": env_id},
                subject="被测环境",
                extra_params={
                    "env_id": env_id,
                    "payload": payload,
                    "keyword": keyword,
                    "is_active": is_active,
                    "page": page,
                    "page_size": page_size,
                },
            )
            if pending is not None:
                return pending
            unmask_confirmed = True
    if action == "delete":
        require(env_id, "delete 需要 env_id")
        # AUDIT-031：删除环境不可撤销，必须两阶段确认
        pending = await ensure_confirmed(
            tool_name="manage_environment",
            action=action,
            params={"env_id": int(env_id)},
            confirm_token=confirm_token,
            preview_factory=lambda: client.request_json("GET", f"/environments/{env_id}/usage"),
            summary=f"删除环境 {env_id}（不可撤销，仍被用例 / 任务引用时后端会拒绝）",
            web_url=web_url("/settings"),
        )
        if pending is not None:
            return pending
        data = await client.request_json("DELETE", f"/environments/{env_id}")
        return McpToolResult(
            summary=f"已删除环境 {env_id}",
            data={"result": data},
            web_url=web_url("/settings"),
        )
    if action == "list":
        safe_page, safe_size = page_params(page, page_size, max_page_size=50)
        data = await client.request_json(
            "GET",
            "/environments",
            params={
                "keyword": keyword,
                "is_active": is_active,
                "page": safe_page,
                "page_size": safe_size,
            },
        )
        items = (data or {}).get("items", [])
        total = int((data or {}).get("total", 0))
        return McpToolResult(
            summary=f"共 {total} 个被测环境，本页 {len(items)} 个"
            + ("（密钥已掩码）" if mask_secrets else ""),
            data={"items": _maybe_mask(items, mask_secrets)},
            pagination=pagination(safe_page, safe_size, total),
            web_url=web_url("/settings"),
        )
    if action == "get":
        require(env_id, "get 需要 env_id")
        data = await client.request_json("GET", f"/environments/{env_id}")
        return McpToolResult(
            summary=f"环境 {data.get('code')} 详情"
            + ("（密钥已掩码）" if mask_secrets else ""),
            data={"environment": _maybe_mask(data, mask_secrets)},
            web_url=web_url("/settings"),
        )
    if action == "create":
        require(payload, "create 需要 payload（EnvironmentCreate 字段）")
        data = await client.request_json("POST", "/environments", json_body=payload)
        return McpToolResult(
            summary=f"已创建环境 {data.get('code')}",
            data={"environment": _maybe_mask(data, mask_secrets)},
            web_url=web_url("/settings"),
        )
    if action == "update":
        require(env_id, "update 需要正整数 env_id（>= 1）", min_value=1)
        require(payload, "update 需要 payload（EnvironmentUpdate 字段）")
        data = await client.request_json(
            "PUT", f"/environments/{env_id}", json_body=payload
        )
        return McpToolResult(
            summary=f"已更新环境 {env_id}",
            data={"environment": _maybe_mask(data, mask_secrets)},
            web_url=web_url("/settings"),
        )
    if action == "usage":
        require(env_id, "usage 需要 env_id")
        data = await client.request_json("GET", f"/environments/{env_id}/usage")
        return McpToolResult(
            summary=f"环境 {env_id} 的引用影响面",
            data={"usage": data},
            web_url=web_url("/settings"),
        )
    if action == "health_check":
        require(env_id, "health_check 需要 env_id")
        data = await client.request_json(
            "POST", f"/environments/{env_id}/health-check"
        )
        return McpToolResult(
            summary=(
                f"环境 {env_id} 探活{'成功' if (data or {}).get('ok') else '失败'}"
                if isinstance(data, dict)
                else f"环境 {env_id} 探活完成"
            ),
            data={"health": data},
            web_url=web_url("/settings"),
        )
    if action == "impact":
        require(env_id, "impact 需要 env_id")
        data = await client.request_json("GET", f"/environments/{env_id}/usage")
        return McpToolResult(
            summary=f"已返回环境 {env_id} 的跨阶段影响面预检",
            data={"impact": data},
            web_url=web_url("/settings"),
        )
    if action == "fork":
        require(env_id, "fork 需要正整数 env_id（>= 1）", min_value=1)
        fork_payload = dict(payload or {})
        require(fork_payload.get("code"), "fork 需要 payload.code（新环境编码，最长 64）")
        require(fork_payload.get("name"), "fork 需要 payload.name（新环境名称，最长 128）")
        body = {"template_id": int(env_id), **fork_payload}
        data = await client.request_json(
            "POST", "/environments/clone-template", json_body=body
        )
        return McpToolResult(
            summary=f"已从环境 {env_id} 派生当前阶段私有副本",
            data={"environment": _maybe_mask(data, mask_secrets)},
            web_url=web_url("/settings"),
        )
    if action == "publish_to_domain":
        require(env_id, "publish_to_domain 需要 env_id")
        eid = int(env_id)
        # MCP-03：发布为业务域共享模板会波及同域全部项目，必须两阶段确认。
        # R5-A03：mask_secrets=False 已在上方合并确认中完成风险确认，不再二次索取冲突 token。
        if not unmask_confirmed:
            pending = await ensure_confirmed(
                tool_name="manage_environment",
                action="publish_to_domain",
                params={"env_id": eid, "mask_secrets": bool(mask_secrets)},
                confirm_token=confirm_token,
                preview_factory=lambda: client.request_json("GET", f"/environments/{eid}/usage"),
                summary=f"将环境 {eid} 发布为业务域共享脱敏协议模板（同域全部项目可见、可克隆）",
                web_url=web_url("/settings"),
                hints=["预览为该环境当前的引用影响面"],
            )
            if pending is not None:
                return pending
        data = await client.request_json(
            "PUT",
            f"/environments/{eid}",
            json_body={"share_template_in_domain": True},
        )
        return McpToolResult(
            summary=f"已发布环境 {eid} 作为业务域共享脱敏协议模板",
            data={"environment": _maybe_mask(data, mask_secrets)},
            web_url=web_url("/settings"),
        )
    if action == "sync":
        require(env_id, "sync 需要 env_id")
        require(
            payload and payload.get("template_id"),
            "sync 需要 payload.template_id（上游业务域共享环境）",
        )
        data = await client.request_json(
            "POST", f"/environments/{env_id}/sync-protocol", json_body=dict(payload or {})
        )
        return McpToolResult(
            summary=f"已吸收环境 {env_id} 的上游共享协议",
            data={"environment": _maybe_mask(data, mask_secrets)},
            web_url=web_url("/settings"),
        )
    raise ValueError(f"未知 action: {action}")


async def environment_variables_and_debug(
    client: InternalBackendClient,
    *,
    action: str,
    env_id: int,
    payload: dict[str, Any] | None = None,
    mask_secrets: bool = True,
    confirm_token: str | None = None,
) -> McpToolResult:
    unmask_confirmed = False
    if action == "replace_variables":
        # D-08：在 unmask 两阶段确认前校验完整 payload schema（variables 必须是列表），
        # 避免无效请求先走完确认流程再后端 422。
        if not isinstance(payload, dict) or not isinstance(
            payload.get("variables"), list
        ):
            require(None, "replace_variables 需要 payload（variables 列表）")
    elif action in {"preview", "debug_chat"}:
        # P3-03 / R-05：必填 payload 及合法 case_id（正整数，拒绝 bool/str/None）
        # 必须在 unmask 两阶段确认前校验，避免消耗票据后才在确认后返回 422。
        case_id = payload.get("case_id") if isinstance(payload, dict) else None
        if not (
            isinstance(payload, dict)
            and isinstance(case_id, int)
            and not isinstance(case_id, bool)
            and case_id >= 1
        ):
            require(None, f"{action} 需要 payload（至少包含正整数 case_id）")
    if unmask_required(mask_secrets, action):
        # MCP-08 / R3-A15：关闭脱敏必须两阶段确认，且全部动作参数（含 payload）
        # 纳入确认指纹，篡改入参不可复用票据。
        target: dict[str, Any] = {"action": action, "env_id": env_id}
        variables = (payload or {}).get("variables") if isinstance(payload, dict) else None
        variable_count = len(variables) if isinstance(variables, (list, dict)) else 0
        if action == "replace_variables":
            target["variable_count"] = variable_count

            async def _replace_unmask_preview() -> Any:
                return {
                    "mask_secrets": False,
                    "target": {
                        "action": action,
                        "env_id": int(env_id),
                        "variable_count": variable_count,
                    },
                    "warning": (
                        "确认后将整体覆盖环境变量池，且返回的密钥 / 凭据为明文，"
                        "将直接进入外部模型上下文"
                    ),
                }

            # SR-19：replace_variables + mask_secrets=False 合并提示「覆盖变量池 + 明文返回风险」。
            pending = await ensure_confirmed(
                tool_name="manage_environment_variables_and_debug",
                action="replace_variables",
                params={
                    "env_id": int(env_id),
                    "payload": payload,
                    "mask_secrets": False,
                    "unmask": True,
                },
                confirm_token=confirm_token,
                preview_factory=_replace_unmask_preview,
                summary=(
                    f"整体覆盖环境 {env_id} 的变量池（共 {variable_count} 个变量，"
                    "原变量将被替换），并关闭敏感信息掩码（密钥 / 凭据将以明文返回给外部模型）"
                ),
                web_url=web_url("/settings"),
                hints=[
                    "预览仅包含变量数量，不包含变量值",
                    "如只需覆盖变量且保持掩码，请使用 mask_secrets=True（默认掩码）",
                ],
            )
            if pending is not None:
                return pending
            unmask_confirmed = True
        else:
            pending = await unmask_confirmation(
                tool_name="manage_environment_variables_and_debug",
                confirm_token=confirm_token,
                target=target,
                subject="环境变量池",
                extra_params={"env_id": int(env_id), "payload": payload},
            )
            if pending is not None:
                return pending
            unmask_confirmed = True
    if action == "list_variables":
        data = await client.request_json("GET", f"/environments/{env_id}/variables")
        return McpToolResult(
            summary=f"环境 {env_id} 变量池"
            + ("（敏感值已掩码）" if mask_secrets else "（明文）"),
            data={"variables": _maybe_mask(data, mask_secrets)},
            web_url=web_url("/settings"),
        )
    if action == "replace_variables":
        require(payload, "replace_variables 需要 payload（variables 列表）")
        variables = payload.get("variables")
        variable_count = len(variables) if isinstance(variables, (list, dict)) else 0

        async def _variables_preview() -> Any:
            return {"env_id": int(env_id), "variable_count": variable_count}

        # MCP-03：整体覆盖环境变量池不可撤销，必须两阶段确认（指纹覆盖完整入参，预览不含变量值）；
        # mask_secrets=False 已在上方独立 unmask 确认中完成风险确认，不再二次索取冲突 token。
        if not unmask_confirmed:
            pending = await ensure_confirmed(
                tool_name="manage_environment_variables_and_debug",
                action="replace_variables",
                params={
                    "env_id": int(env_id),
                    "payload": payload,
                    "mask_secrets": mask_secrets,
                },
                confirm_token=confirm_token,
                preview_factory=_variables_preview,
                summary=f"整体覆盖环境 {env_id} 的变量池（共 {variable_count} 个变量，原变量将被替换）",
                web_url=web_url("/settings"),
            )
            if pending is not None:
                return pending
        data = await client.request_json(
            "PUT", f"/environments/{env_id}/variables", json_body=payload
        )
        return McpToolResult(
            summary=f"已覆盖环境 {env_id} 的变量池",
            data={"variables": _maybe_mask(data, mask_secrets)},
            web_url=web_url("/settings"),
        )
    if action == "preview":
        require(payload, "preview 需要 payload（至少包含 case_id）")
        data = await client.request_json(
            "POST", f"/environments/{env_id}/preview", json_body=payload
        )
        return McpToolResult(
            summary=f"已生成环境 {env_id} 的 Jinja2 报文预览",
            data={"preview": _maybe_mask(data, mask_secrets)},
            web_url=web_url("/settings"),
        )
    if action == "debug_chat":
        require(payload, "debug_chat 需要 payload（至少包含 case_id）")
        data = await client.request_json(
            "POST", f"/environments/{env_id}/debug-chat", json_body=payload
        )
        return McpToolResult(
            summary=f"已向环境 {env_id} 直发调试请求（不落库）",
            data={"result": _maybe_mask(data, mask_secrets)},
            web_url=web_url("/settings"),
        )
    raise ValueError(f"未知 action: {action}")


async def manage_model(
    client: InternalBackendClient,
    *,
    action: str,
    model_id: int | None = None,
    payload: dict[str, Any] | None = None,
    keyword: str | None = None,
    mask_secrets: bool = True,
    page: int = 1,
    page_size: int = 20,
    confirm_token: str | None = None,
) -> McpToolResult:
    if unmask_required(mask_secrets, action):
        # MCP-08：关闭 API Key 脱敏必须两阶段确认
        # R3-A15：完整动作参数纳入确认指纹，篡改 payload / 分页筛选不可复用票据。
        pending = await unmask_confirmation(
            tool_name="manage_model",
            confirm_token=confirm_token,
            target={"action": action, "model_id": model_id},
            subject="模型注册",
            extra_params={
                "model_id": model_id,
                "payload": payload,
                "keyword": keyword,
                "page": page,
                "page_size": page_size,
            },
        )
        if pending is not None:
            return pending
    if action == "list":
        safe_page, safe_size = page_params(page, page_size, max_page_size=50)
        params: dict[str, Any] = {
            "keyword": keyword,
            "page": safe_page,
            "page_size": safe_size,
        }
        if payload:
            for key in ("role", "connection_type", "is_active"):
                if payload.get(key) is not None:
                    params[key] = payload[key]
        data = await client.request_json("GET", "/models", params=params)
        items = (data or {}).get("items", [])
        total = int((data or {}).get("total", 0))
        return McpToolResult(
            summary=f"共 {total} 个已注册模型，本页 {len(items)} 个"
            + ("（API Key 已掩码）" if mask_secrets else ""),
            data={"items": _maybe_mask(items, mask_secrets)},
            pagination=pagination(safe_page, safe_size, total),
            web_url=web_url("/settings"),
        )
    if action == "get":
        require(model_id, "get 需要 model_id")
        data = await client.request_json("GET", f"/models/{model_id}")
        return McpToolResult(
            summary=f"模型 {data.get('code')} 详情"
            + ("（API Key 已掩码）" if mask_secrets else ""),
            data={"model": _maybe_mask(data, mask_secrets)},
            web_url=web_url("/settings"),
        )
    if action == "create":
        require(payload, "create 需要 payload（ModelConfigCreate 字段）")
        data = await client.request_json("POST", "/models", json_body=payload)
        return McpToolResult(
            summary=f"已注册模型 {data.get('code')}",
            data={"model": _maybe_mask(data, mask_secrets)},
            web_url=web_url("/settings"),
        )
    if action == "update":
        require(model_id, "update 需要 model_id")
        require(payload, "update 需要 payload（ModelConfigUpdate 字段）")
        data = await client.request_json(
            "PUT", f"/models/{model_id}", json_body=payload
        )
        return McpToolResult(
            summary=f"已更新模型 {model_id}",
            data={"model": _maybe_mask(data, mask_secrets)},
            web_url=web_url("/settings"),
        )
    if action == "delete":
        require(model_id, "delete 需要 model_id")
        # AUDIT-031：删除模型不可撤销，必须两阶段确认
        pending = await ensure_confirmed(
            tool_name="manage_model",
            action=action,
            params={"model_id": int(model_id)},
            confirm_token=confirm_token,
            preview_factory=lambda: client.request_json("GET", f"/models/{model_id}"),
            summary=f"删除模型 {model_id}（不可撤销）",
            web_url=web_url("/settings"),
        )
        if pending is not None:
            return pending
        data = await client.request_json("DELETE", f"/models/{model_id}")
        return McpToolResult(
            summary=f"已删除模型 {model_id}",
            data={"result": data},
            web_url=web_url("/settings"),
        )
    if action == "test":
        require(model_id, "test 需要 model_id")
        data = await client.request_json("POST", f"/models/{model_id}/test")
        return McpToolResult(
            summary=f"模型 {model_id} 连通性测试完成",
            data={"test": _maybe_mask(data, mask_secrets)},
            web_url=web_url("/settings"),
        )
    if action == "opencode_catalog":
        data = await client.request_json(
            "POST", "/models/opencode/catalog", json_body=payload or {}
        )
        return McpToolResult(
            summary="已拉取 OpenCode 模型与 Agent 目录",
            data={"catalog": _maybe_mask(data, mask_secrets)},
            web_url=web_url("/settings"),
        )
    raise ValueError(f"未知 action: {action}")


async def manage_prompt(
    client: InternalBackendClient,
    *,
    action: str,
    template_id: int | None = None,
    version: int | None = None,
    payload: dict[str, Any] | None = None,
    keyword: str | None = None,
    page: int = 1,
    page_size: int = 20,
    confirm_token: str | None = None,
) -> McpToolResult:
    if action in {"impact", "fork", "publish_to_domain", "sync"}:
        tid = int(require(template_id, f"{action} 需要 template_id"))
        return await _l2_action(
            client,
            base_path="/prompts",
            asset_id=tid,
            action=action,
            payload=payload,
            confirm_token=confirm_token,
            tool_name="manage_prompt",
        )
    if action == "rollback":
        # D-08：version 必须是正整数（>= 1，拒绝 0/负数/bool），且在确认前校验。
        tid = int(
            require(template_id, "rollback 需要正整数 template_id（>= 1）", min_value=1)
        )
        vid = int(require(version, "rollback 需要正整数 version（>= 1）", min_value=1))
        rollback_payload = dict(payload or {})
        note = rollback_payload.get("note")
        rollback_params = {
            "template_id": tid,
            "version": vid,
            "payload": rollback_payload,
        }

        async def _rollback_preview() -> Any:
            return {
                "action": "rollback",
                "template_id": tid,
                "target_version": vid,
                "note": note,
                "effect": "基于历史版本生成新的递增版本，保留完整版本历史与审计记录",
            }

        pending = await ensure_confirmed(
            tool_name="manage_prompt",
            action="rollback",
            params=rollback_params,
            confirm_token=confirm_token,
            preview_factory=_rollback_preview,
            summary=(
                f"回滚 Prompt 模板 {tid} 到 v{vid}"
                "（将生成新的递增版本，历史版本保留）"
            ),
            web_url=web_url("/prompts"),
            hints=["预览包含目标模板与版本；确认后生成新版本，历史版本不会删除"],
        )
        if pending is not None:
            return pending
        body: dict[str, Any] = {"target_version": vid}
        changelog = note if note is not None else rollback_payload.get("changelog")
        if changelog:
            body["changelog"] = str(changelog)[:512]
        data = await client.request_json(
            "POST", f"/prompts/{tid}/rollback", json_body=body
        )
        return McpToolResult(
            summary=f"已将 Prompt 模板 {tid} 回滚到 v{vid}（生成新版本）",
            data={"template": data},
            web_url=web_url("/prompts"),
        )
    if action == "list":
        safe_page, safe_size = page_params(page, page_size, max_page_size=50)
        params: dict[str, Any] = {
            "keyword": keyword,
            "page": safe_page,
            "page_size": safe_size,
        }
        if payload:
            for key in ("template_type", "is_active"):
                if payload.get(key) is not None:
                    params[key] = payload[key]
        data = await client.request_json("GET", "/prompts", params=params)
        items = (data or {}).get("items", [])
        total = int((data or {}).get("total", 0))
        return McpToolResult(
            summary=f"共 {total} 个 Prompt 模板，本页 {len(items)} 个",
            data={"items": items},
            pagination=pagination(safe_page, safe_size, total),
            web_url=web_url("/prompts"),
        )
    if action == "get":
        require(template_id, "get 需要 template_id")
        data = await client.request_json("GET", f"/prompts/{template_id}")
        return McpToolResult(
            summary=f"模板 {data.get('code')} 详情（含全部版本）",
            data={"template": data},
            web_url=web_url("/prompts"),
        )
    if action == "create":
        require(payload, "create 需要 payload（PromptCreate 字段）")
        data = await client.request_json("POST", "/prompts", json_body=payload)
        return McpToolResult(
            summary=f"已创建 Prompt 模板 {data.get('code')}",
            data={"template": data},
            web_url=web_url("/prompts"),
        )
    if action == "update":
        require(template_id, "update 需要 template_id")
        require(payload, "update 需要 payload（PromptUpdate 字段）")
        data = await client.request_json(
            "PUT", f"/prompts/{template_id}", json_body=payload
        )
        return McpToolResult(
            summary=f"已更新 Prompt 模板 {template_id}",
            data={"template": data},
            web_url=web_url("/prompts"),
        )
    if action == "delete":
        require(template_id, "delete 需要 template_id")
        # AUDIT-031：删除 Prompt 模板不可撤销，必须两阶段确认
        pending = await ensure_confirmed(
            tool_name="manage_prompt",
            action=action,
            params={"template_id": int(template_id)},
            confirm_token=confirm_token,
            preview_factory=lambda: client.request_json(
                "GET", f"/prompts/{template_id}/usage"
            ),
            summary=f"删除 Prompt 模板 {template_id}（不可撤销，仍被引用时后端会拒绝）",
            web_url=web_url("/prompts"),
        )
        if pending is not None:
            return pending
        data = await client.request_json("DELETE", f"/prompts/{template_id}")
        return McpToolResult(
            summary=f"已删除 Prompt 模板 {template_id}",
            data={"result": data},
            web_url=web_url("/prompts"),
        )
    if action == "create_version":
        require(template_id, "create_version 需要 template_id")
        require(payload, "create_version 需要 payload（至少包含 content）")
        tid = int(template_id)
        # MCP-03：发布新版本会影响全部引用该模板的用例，必须两阶段确认
        pending = await ensure_confirmed(
            tool_name="manage_prompt",
            action="create_version",
            params={"template_id": tid, "payload": payload},
            confirm_token=confirm_token,
            preview_factory=lambda: client.request_json("GET", f"/prompts/{tid}/usage"),
            summary=f"发布 Prompt 模板 {tid} 的新版本（影响全部引用该模板的用例）",
            web_url=web_url("/prompts"),
            hints=["预览为该模板当前的引用影响面"],
        )
        if pending is not None:
            return pending
        data = await client.request_json(
            "POST", f"/prompts/{template_id}/versions", json_body=payload
        )
        return McpToolResult(
            summary=f"已为模板 {template_id} 创建新版本",
            data={"version": data},
            web_url=web_url("/prompts"),
        )
    if action == "get_version":
        require(template_id, "get_version 需要 template_id")
        require(version, "get_version 需要 version")
        data = await client.request_json(
            "GET", f"/prompts/{template_id}/versions/{version}"
        )
        return McpToolResult(
            summary=f"模板 {template_id} 的 v{version} 内容",
            data={"version": data},
            web_url=web_url("/prompts"),
        )
    if action == "usage":
        require(template_id, "usage 需要 template_id")
        data = await client.request_json("GET", f"/prompts/{template_id}/usage")
        return McpToolResult(
            summary=f"模板 {template_id} 被 {data.get('ref_count', 0)} 处引用"
            if isinstance(data, dict)
            else f"模板 {template_id} 引用影响面",
            data={"usage": data},
            web_url=web_url("/prompts"),
        )
    if action == "sandbox":
        require(template_id, "sandbox 需要 template_id")
        require(payload, "sandbox 需要 payload（至少包含 mode）")
        data = await client.request_json(
            "POST", f"/prompts/{template_id}/sandbox", json_body=payload
        )
        return McpToolResult(
            summary=f"模板 {template_id} 沙盒试跑完成",
            data={"sandbox": data},
            web_url=web_url("/prompts"),
        )
    raise ValueError(f"未知 action: {action}")


async def manage_telemetry_provider(
    client: InternalBackendClient,
    *,
    action: str,
    provider_id: int | None = None,
    payload: dict[str, Any] | None = None,
    keyword: str | None = None,
    page: int = 1,
    page_size: int = 20,
    mask_secrets: bool = True,
    confirm_token: str | None = None,
) -> McpToolResult:
    """TelemetryProvider 管理（默认掩码 auth_config 密钥字段）。"""
    unmask_confirmed = False
    if unmask_required(mask_secrets, action):
        if action == "publish_to_domain":
            # A4-01：发布动作本身已有两阶段确认；mask_secrets=False 时合并为一次
            # 同时绑定 provider_id / payload / mask_secrets=false / unmask=true 的确认，
            # 确认通过后跳过 _l2_action 的二次确认，避免双 token 互消死循环。
            pid = int(require(provider_id, "publish_to_domain 需要 provider_id"))

            async def _publish_unmask_preview() -> Any:
                impact = await client.request_json(
                    "GET", f"/telemetry-providers/{pid}/impact"
                )
                return {
                    "mask_secrets": False,
                    "target": {"action": action, "provider_id": pid},
                    "impact": impact,
                    "warning": "确认后返回的密钥 / 凭据为明文，将直接进入外部模型上下文",
                }

            pending = await ensure_confirmed(
                tool_name="manage_telemetry_provider",
                action="publish_to_domain",
                params={
                    "provider_id": pid,
                    "payload": payload or {},
                    "mask_secrets": False,
                    "unmask": True,
                },
                confirm_token=confirm_token,
                preview_factory=_publish_unmask_preview,
                summary=(
                    f"将外部 Telemetry 底座 #{pid} 发布为业务域共享，并关闭敏感信息掩码"
                    "（密钥 / 凭据将以明文返回给外部模型）"
                ),
                hints=[
                    "预览为该底座当前的跨阶段影响面",
                    "如只需发布，请保持 mask_secrets=True（默认掩码）",
                ],
            )
            if pending is not None:
                return pending
            unmask_confirmed = True
        else:
            # MCP-08：关闭脱敏必须两阶段确认
            # R3-A15：完整动作参数纳入确认指纹，篡改 payload / 分页筛选不可复用票据。
            pending = await unmask_confirmation(
                tool_name="manage_telemetry_provider",
                confirm_token=confirm_token,
                target={"action": action, "provider_id": provider_id},
                subject="外部 Telemetry 底座",
                extra_params={
                    "provider_id": provider_id,
                    "payload": payload,
                    "keyword": keyword,
                    "page": page,
                    "page_size": page_size,
                },
            )
            if pending is not None:
                return pending
    if action in {"impact", "fork", "publish_to_domain", "sync", "deprecate"}:
        pid = int(require(provider_id, f"{action} 需要 provider_id"))
        return await _l2_action(
            client,
            base_path="/telemetry-providers",
            asset_id=pid,
            action=action,
            payload=payload,
            confirm_token=confirm_token,
            tool_name="manage_telemetry_provider",
            skip_confirm=unmask_confirmed and action == "publish_to_domain",
        )
    if action == "list_types":
        data = await client.request_json("GET", "/telemetry-providers/provider-types")
        return McpToolResult(
            summary=f"返回 {len(data) if isinstance(data, list) else 0} 种 Telemetry Provider 类型",
            data={"items": data if isinstance(data, list) else []},
        )
    if action == "list":
        safe_page, safe_size = page_params(page, page_size, max_page_size=50)
        data = await client.request_json(
            "GET",
            "/telemetry-providers",
            params={
                "keyword": keyword,
                "page": safe_page,
                "page_size": safe_size,
            },
        )
        items = (data or {}).get("items", [])
        total = int((data or {}).get("total", 0))
        return McpToolResult(
            summary=f"共 {total} 个外部底座，本页 {len(items)} 个",
            data={"items": _maybe_mask(items, mask_secrets)},
            pagination=pagination(safe_page, safe_size, total),
            web_url=web_url("/settings"),
        )
    if action == "get":
        pid = int(require(provider_id, "get 需要 provider_id"))
        data = await client.request_json("GET", f"/telemetry-providers/{pid}")
        return McpToolResult(
            summary=f"Telemetry Provider #{pid} 详情",
            data={"provider": _maybe_mask(data, mask_secrets)},
        )
    if action == "create":
        require(payload, "create 需要 payload")
        data = await client.request_json(
            "POST", "/telemetry-providers", json_body=payload
        )
        return McpToolResult(
            summary="已创建 Telemetry Provider",
            data={"provider": _maybe_mask(data, mask_secrets)},
        )
    if action == "update":
        pid = int(require(provider_id, "update 需要 provider_id"))
        require(payload, "update 需要 payload")
        data = await client.request_json(
            "PUT", f"/telemetry-providers/{pid}", json_body=payload
        )
        return McpToolResult(
            summary=f"已更新 Telemetry Provider #{pid}",
            data={"provider": _maybe_mask(data, mask_secrets)},
        )
    if action == "delete":
        pid = int(require(provider_id, "delete 需要 provider_id"))
        # AUDIT-031：删除 Telemetry 底座不可撤销，必须两阶段确认
        pending = await ensure_confirmed(
            tool_name="manage_telemetry_provider",
            action=action,
            params={"provider_id": pid},
            confirm_token=confirm_token,
            preview_factory=lambda: client.request_json("GET", f"/telemetry-providers/{pid}"),
            summary=f"删除 Telemetry Provider #{pid}（不可撤销）",
        )
        if pending is not None:
            return pending
        data = await client.request_json("DELETE", f"/telemetry-providers/{pid}")
        return McpToolResult(summary=f"已删除 Telemetry Provider #{pid}", data=data)
    if action == "probe":
        pid = int(require(provider_id, "probe 需要 provider_id"))
        data = await client.request_json(
            "POST", f"/telemetry-providers/{pid}/probe", json_body=dict(payload or {})
        )
        return McpToolResult(
            summary=f"已探活 Telemetry Provider #{pid}",
            data=_maybe_mask(data, mask_secrets),
        )
    raise ValueError(f"未知的 manage_telemetry_provider action: {action}")


def register(mcp: FastMCP, client: InternalBackendClient) -> None:
    @mcp.tool(
        name="manage_environment",
        title="被测环境 CRUD、L2 协作、影响面与探活",
        annotations=_MANAGE,
    )
    async def manage_environment_tool(
        action: Literal[
            "list",
            "get",
            "create",
            "update",
            "delete",
            "usage",
            "health_check",
            "impact",
            "fork",
            "publish_to_domain",
            "sync",
        ],
        env_id: int | None = None,
        payload: dict[str, Any] | None = None,
        keyword: str | None = None,
        is_active: bool | None = None,
        mask_secrets: bool = True,
        page: int = 1,
        page_size: int = 20,
        project_id: int | None = None,
        project_code: str | None = None,
        confirm_token: str | None = None,
    ) -> McpToolResult:
        """全覆盖环境管理、L2 协作与探活；默认掩码密码字段。

        ``action="fork"`` 必须在 ``payload`` 中提供 ``code`` 与 ``name``
        （后端 clone-template 强制要求），否则工具入口直接返回友好错误。

        ``action="delete"`` 为两阶段确认：首次调用只返回引用影响面与 ``confirm_token``，
        需在 120 秒内携带相同参数与 ``confirm_token`` 再次调用才真正删除。

        ``create`` / ``update`` 的 ``payload`` 支持 ``max_concurrency``（1–1000，
        默认 10），用于限制单环境对被测系统的并发冲击；``timeout_seconds`` 上限
        已放宽到 3600 秒，长阻塞任务需确保多轮总耗时小于集群
        ``CASE_HARD_TIMEOUT_SECONDS``。从协议模板克隆时并发重置为默认 10，
        ``sync`` 只同步协议结构、不会覆盖目标环境的并发配置。
        """
        async def _run() -> McpToolResult:
            async with project_scope(project_id, project_code):
                return await manage_environment(
                    client,
                    action=action,
                    env_id=env_id,
                    payload=payload,
                    keyword=keyword,
                    is_active=is_active,
                    mask_secrets=mask_secrets,
                    page=page,
                    page_size=page_size,
                    confirm_token=confirm_token,
                )

        return await guarded(_run, summary="环境管理操作")

    @mcp.tool(
        name="manage_environment_variables_and_debug",
        title="环境变量池、报文预览与直发调试",
        annotations=_MANAGE,
    )
    async def manage_environment_variables_and_debug(
        action: Literal[
            "list_variables", "replace_variables", "preview", "debug_chat"
        ],
        env_id: int,
        payload: dict[str, Any] | None = None,
        mask_secrets: bool = True,
        confirm_token: str | None = None,
        project_id: int | None = None,
        project_code: str | None = None,
    ) -> McpToolResult:
        """管理环境变量池、预览 Jinja2 报文与不落库直发调试。

        ``action="replace_variables"``（整体覆盖变量池）为两阶段确认：首次调用只返回
        变量数量预览与 ``confirm_token``，需在 120 秒内携带相同参数与 ``confirm_token`` 再次调用才执行。
        ``mask_secrets=False`` 需独立 unmask 风险确认，确认指纹绑定完整入参与 ``mask_secrets``。
        """

        async def _run() -> McpToolResult:
            async with project_scope(project_id, project_code):
                return await environment_variables_and_debug(
                    client,
                    action=action,
                    env_id=env_id,
                    payload=payload,
                    mask_secrets=mask_secrets,
                    confirm_token=confirm_token,
                )

        return await guarded(_run, summary="环境变量/调试操作")

    @mcp.tool(
        name="manage_model",
        title="LLM 模型注册、测通与 OpenCode 目录",
        annotations=_MANAGE,
    )
    async def manage_model_tool(
        action: Literal[
            "list", "get", "create", "update", "delete", "test", "opencode_catalog"
        ],
        model_id: int | None = None,
        payload: dict[str, Any] | None = None,
        keyword: str | None = None,
        mask_secrets: bool = True,
        page: int = 1,
        page_size: int = 20,
        confirm_token: str | None = None,
        project_id: int | None = None,
        project_code: str | None = None,
    ) -> McpToolResult:
        """管理模拟器/裁判/用例编写模型、连通性测试及 OpenCode 目录。

        ``action="delete"`` 与 ``mask_secrets=False``（关闭 API Key 脱敏）均为两阶段确认：
        首次调用只返回模型快照 / 风险提示与 ``confirm_token``。
        """

        async def _run() -> McpToolResult:
            async with project_scope(project_id, project_code):
                return await manage_model(
                    client,
                    action=action,
                    model_id=model_id,
                    payload=payload,
                    keyword=keyword,
                    mask_secrets=mask_secrets,
                    page=page,
                    page_size=page_size,
                    confirm_token=confirm_token,
                )

        return await guarded(_run, summary="模型管理操作")

    @mcp.tool(
        name="manage_prompt",
        title="Prompt 模板、版本管理与沙盒试跑",
        annotations=_MANAGE,
    )
    async def manage_prompt_tool(
        action: Literal[
            "list",
            "get",
            "create",
            "update",
            "delete",
            "create_version",
            "get_version",
            "usage",
            "sandbox",
            "rollback",
            "impact",
            "fork",
            "publish_to_domain",
            "sync",
        ],
        template_id: int | None = None,
        version: int | None = None,
        payload: dict[str, Any] | None = None,
        keyword: str | None = None,
        page: int = 1,
        page_size: int = 20,
        project_id: int | None = None,
        project_code: str | None = None,
        confirm_token: str | None = None,
    ) -> McpToolResult:
        """完整覆盖 Prompt 全生命周期、引用影响面分析与在线沙盒试跑。

        ``action="delete"`` / ``create_version`` / ``rollback`` 为两阶段确认：
        首次调用只返回引用影响面或目标版本预览与 ``confirm_token``。
        ``action="rollback"`` 需要 ``template_id`` 与 ``version``（``payload.note`` /
        ``payload.changelog`` 可选），对应后端权限 ``prompt:rollback``，确认后生成新的递增版本。
        """

        async def _run() -> McpToolResult:
            async with project_scope(project_id, project_code):
                return await manage_prompt(
                    client,
                    action=action,
                    template_id=template_id,
                    version=version,
                    payload=payload,
                    keyword=keyword,
                    page=page,
                    page_size=page_size,
                    confirm_token=confirm_token,
                )

        return await guarded(_run, summary="Prompt 管理操作")

    @mcp.tool(
        name="manage_telemetry_provider",
        title="外部 Telemetry 底座管理",
        annotations=_MANAGE,
    )
    async def manage_telemetry_provider_tool(
        action: Literal[
            "list_types",
            "list",
            "get",
            "create",
            "update",
            "delete",
            "probe",
            "impact",
            "fork",
            "publish_to_domain",
            "sync",
            "deprecate",
        ],
        provider_id: int | None = None,
        payload: dict[str, Any] | None = None,
        keyword: str | None = None,
        page: int = 1,
        page_size: int = 20,
        mask_secrets: bool = True,
        project_id: int | None = None,
        project_code: str | None = None,
        confirm_token: str | None = None,
    ) -> McpToolResult:
        """维护 TelemetryProvider；默认掩码 auth_config 密钥字段。

        ``create`` / ``update`` 的 ``payload`` 支持 ``max_concurrency``（1–1000，
        默认 20），该限制跨环境共享，仅在真正调用遥测接口期间占用 Provider 槽位；
        探活与手工重拉在槽位拥塞时返回 429 友好提示。
        ``action="delete"`` 为两阶段确认：首次调用只返回底座快照与 ``confirm_token``。
        ``action="publish_to_domain"`` 为两阶段确认；与 ``mask_secrets=False`` 同时
        使用时合并为单次确认（同时绑定目标、载荷与明文回显风险），不会二次消费票据。
        """

        async def _run() -> McpToolResult:
            async with project_scope(project_id, project_code):
                return await manage_telemetry_provider(
                    client,
                    action=action,
                    provider_id=provider_id,
                    payload=payload,
                    keyword=keyword,
                    page=page,
                    page_size=page_size,
                    mask_secrets=mask_secrets,
                    confirm_token=confirm_token,
                )

        return await guarded(_run, summary="Telemetry Provider 管理")
