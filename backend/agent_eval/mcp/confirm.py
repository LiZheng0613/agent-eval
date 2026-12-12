"""MCP 破坏性工具的服务端两阶段确认门禁（R2 FINAL-29）。

流程::

    第一次调用（未带 confirm_token）
        → 绝不执行破坏性操作，返回预览摘要 + 一次性 confirm_token（TTL 120s）
    第二次调用（携带 confirm_token）
        → 校验 token 有效且「tool_name + action + project_id + 参数摘要」匹配
        → 原子消费 token 后真正执行

token 绑定操作指纹：任何参数变化都会导致指纹不匹配，必须重新预览确认。
token 存储在 Redis（带 TTL），Redis 不可用时降级进程内（同样带过期）。
"""

from __future__ import annotations

import hashlib
import json
import secrets
from collections.abc import Awaitable, Callable
from typing import Any

from agent_eval.core.context import (
    mcp_actor_id_var,
    mcp_project_code_override_var,
    mcp_project_id_var,
    mcp_token_id_var,
    mcp_token_var,
)
from agent_eval.core.control_store import control_store
from agent_eval.mcp.client import BackendError
from agent_eval.mcp.project_echo import project_echo, project_prefix
from agent_eval.mcp.schemas import McpToolResult

#: 确认 token 有效期（秒）
CONFIRM_TTL_SECONDS = 120
_NAMESPACE = "mcp:confirm"
_TRUNCATION_NOTE = "…[预览过大，已截断]"
_PREVIEW_MAX_CHARS = 4000


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _actor_identity() -> str:
    """当前操作者标识：PAT 所属用户 + 令牌 ID 优先，其次令牌本身（开发兼容模式），最后匿名。

    MCP-06：同一用户的两枚令牌不可互用确认票据，因此身份中必须带上 ``token_id``。
    """
    actor_id = mcp_actor_id_var.get()
    if actor_id is not None:
        token_id = mcp_token_id_var.get()
        if token_id is not None:
            return f"user:{int(actor_id)}:token:{int(token_id)}"
        return f"user:{int(actor_id)}"
    token = mcp_token_var.get()
    if token:
        return f"token:{token}"
    return "anonymous"


def confirm_fingerprint(*, tool_name: str, action: str, params: Any) -> str:
    """操作指纹：actor + tool_name + action + project_id/code + 参数摘要（sha256）。"""
    payload = {
        "actor": _actor_identity(),
        "tool": tool_name,
        "action": action,
        # 同时绑定 project_id 与 project_code：USER/GLOBAL 令牌按 project_code 切换项目时
        # 也必须改变指纹，防止同一枚确认票据跨项目重放（P0-01）。
        "project_id": mcp_project_id_var.get(),
        "project_code": mcp_project_code_override_var.get(),
        "params": params,
    }
    return hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()


def _preview_summary(preview: Any) -> Any:
    text = _canonical(preview)
    if len(text) <= _PREVIEW_MAX_CHARS:
        return preview
    return text[:_PREVIEW_MAX_CHARS] + _TRUNCATION_NOTE


async def issue_confirm_token(
    *,
    tool_name: str,
    action: str,
    params: Any,
    preview: Any,
    summary: str,
    hints: list[str] | None = None,
    web_url: str | None = None,
) -> McpToolResult:
    """签发一次性确认 token 并返回「需要二次确认」结果（绝不执行破坏性操作）。

    MCP-06：返回值的 ``summary`` 以 ``[项目: 名称 (code)]`` 前缀显式标注目标项目，
    ``data.target_project`` 回显本次调用的生效项目，便于用户在确认前核对「改的是哪个项目」。
    """
    token = secrets.token_urlsafe(24)
    fingerprint = confirm_fingerprint(tool_name=tool_name, action=action, params=params)
    await control_store.set_transient(
        _NAMESPACE,
        token,
        json.dumps({"fingerprint": fingerprint}, ensure_ascii=False),
        CONFIRM_TTL_SECONDS,
    )
    target_project = await project_echo()
    return McpToolResult(
        ok=True,
        summary=f"{project_prefix(target_project)}{summary}：需要二次确认，本次未执行任何破坏性操作",
        project=target_project,
        data={
            "confirm_required": True,
            "confirm_token": token,
            "expires_in": CONFIRM_TTL_SECONDS,
            "preview": _preview_summary(preview),
            "target_project": target_project,
            "confirm_with": {
                "confirm_token": token,
                "note": f"请在 {CONFIRM_TTL_SECONDS} 秒内携带相同参数与 confirm_token 重新调用；参数变化需重新预览",
            },
        },
        web_url=web_url,
        hints=[
            *(hints or []),
            "确认预览内容无误后，携带 confirm_token 与完全相同的参数再次调用以执行",
        ],
    )


def invalid_confirm_result(*, summary: str) -> McpToolResult:
    """token 缺失/无效/过期/指纹不匹配：拒绝执行。"""
    return McpToolResult(
        ok=False,
        summary=f"{summary}：确认 token 无效、已过期或参数已变化，未执行任何破坏性操作",
        error={
            "code": "CONFIRM_REQUIRED",
            "status_code": 428,
            "message": "需要有效的二次确认 token（先不带 confirm_token 调用获取预览与 token）",
            "hint": "请先不带 confirm_token 调用以获取预览与 token，再在 120 秒内携带相同参数确认执行",
        },
        hints=["重新调用（不带 confirm_token）获取新的预览与 confirm_token"],
    )


async def consume_confirm_token(
    token: str | None, *, tool_name: str, action: str, params: Any
) -> bool:
    """校验并原子消费确认 token；返回是否有效。无效 token 同样被消费（一次性）。"""
    if not token:
        return False
    raw = await control_store.take_transient(_NAMESPACE, str(token))
    if raw is None:
        return False
    try:
        payload = json.loads(raw)
    except ValueError:
        return False
    expected = confirm_fingerprint(tool_name=tool_name, action=action, params=params)
    return isinstance(payload, dict) and payload.get("fingerprint") == expected


def confirmation_error(*, summary: str) -> BackendError:
    return BackendError(
        428,
        "CONFIRM_REQUIRED",
        f"{summary}：缺少有效的二次确认 token，未执行",
        hint="先不带 confirm_token 调用获取预览与 token，再携带相同参数确认执行",
    )


async def ensure_confirmed(
    *,
    tool_name: str,
    action: str,
    params: Any,
    confirm_token: str | None,
    preview_factory: Callable[[], Awaitable[Any]],
    summary: str,
    hints: list[str] | None = None,
    web_url: str | None = None,
) -> McpToolResult | None:
    """AUDIT-031：两阶段确认的统一入口。

    返回 ``None`` 表示 ``confirm_token`` 有效且指纹一致，调用方可继续执行破坏性动作；
    否则返回「需要二次确认」的结果（预览 + 新签发的 token），本次绝不落库修改。
    """
    if await consume_confirm_token(
        confirm_token, tool_name=tool_name, action=action, params=params
    ):
        return None
    preview = await preview_factory()
    return await issue_confirm_token(
        tool_name=tool_name,
        action=action,
        params=params,
        preview=preview,
        summary=summary,
        hints=hints,
        web_url=web_url,
    )


__all__ = [
    "CONFIRM_TTL_SECONDS",
    "confirm_fingerprint",
    "confirmation_error",
    "consume_confirm_token",
    "ensure_confirmed",
    "invalid_confirm_result",
    "issue_confirm_token",
]
