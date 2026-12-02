"""MCP 响应拼装：脱敏、UTF-8 截断、Trace 裁剪、资源引用与统一错误。

所有工具都通过 :func:`as_call_result` 把 :class:`McpToolResult` 转成
``CallToolResult``，从而同时返回：

* ``structuredContent``：严格符合工具 ``outputSchema`` 的强类型结果；
* ``content``：兼容文本，以及大列表 / Trace 场景下的 ``ResourceLink`` 内容块。
"""

from __future__ import annotations

import json
import re
from typing import Any

from mcp.types import CallToolResult, ResourceLink, TextContent

from billing_qa.core.config import settings
from billing_qa.core.logging import get_logger
from billing_qa.mcp.client import BackendError
from billing_qa.mcp.schemas import (
    McpErrorDetail,
    McpPagination,
    McpResourceRef,
    McpToolResult,
)

logger = get_logger(__name__)

MASK_VALUE = "******"

# 需要整值掩码的敏感字段（key 归一化为小写 + 下划线后匹配）。
_SECRET_KEYS = {
    "authorization",
    "proxy_authorization",
    "cookie",
    "set_cookie",
    "api_key",
    "apikey",
    "x_api_key",
    "secret",
    "secret_key",
    "access_key",
    "access_key_secret",
    "password",
    "pwd",
    "pass",
    "old_password",
    "new_password",
    "serve_password",
    "key_password",
    "private_key",
    "private_key_pem",
    "client_key",
    "client_key_pem",
    "bearer",
    "token",
    "access_token",
    "refresh_token",
    "auth_token",
    "x_auth_token",
    "value_plain",
}

# 名字像密钥但其实是统计数字 / 非敏感枚举，避免误伤。
_NON_SECRET_KEYS = {
    "max_tokens",
    "total_tokens",
    "simulator_tokens",
    "judge_tokens",
    "prompt_tokens",
    "completion_tokens",
    "token_count",
    "token_type",
    "password_set",
    "key_password_set",
}

# HTTP 头既可能写成 Authorization，也可能写成 X-API-Key / X-Auth-Token，
# 因此先把 - 归一化为 _，再同时兼容下划线 / 连字符风格。
_SECRET_KEY_RE = re.compile(
    r"(^|_)(api_?key|secret|password|token|credential|authorization)$", re.IGNORECASE
)


def _is_secret_key(key: str) -> bool:
    lowered = key.strip().lower().replace("-", "_")
    if lowered in _NON_SECRET_KEYS:
        return False
    if lowered.endswith("_masked") or lowered.endswith("_set"):
        return False
    return lowered in _SECRET_KEYS or bool(_SECRET_KEY_RE.search(lowered))


def mask_payload(value: Any, *, mask: bool = True) -> Any:
    """递归掩码敏感字段；``mask=False`` 时原样返回。"""
    if not mask:
        return value
    if isinstance(value, dict):
        masked: dict[str, Any] = {}
        for key, item in value.items():
            if _is_secret_key(str(key)) and isinstance(
                item, (str, dict, list)
            ):
                masked[key] = MASK_VALUE
            else:
                masked[key] = mask_payload(item, mask=True)
        return masked
    if isinstance(value, list):
        return [mask_payload(item, mask=True) for item in value]
    return value


def truncate_utf8(text: str, max_bytes: int) -> tuple[str, bool]:
    """按 UTF-8 字节上限安全截断，返回 (文本, 是否被截断)。"""
    if max_bytes <= 0:
        return "", bool(text)
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text, False
    return raw[:max_bytes].decode("utf-8", errors="ignore"), True


def slice_utf8(text: str, offset: int, max_bytes: int) -> tuple[str, bool]:
    """按字节偏移切片读取：返回 (片段, 是否还有后续内容)。"""
    raw = text.encode("utf-8")
    start = max(0, min(offset, len(raw)))
    end = start + max(0, max_bytes)
    fragment = raw[start:end].decode("utf-8", errors="ignore")
    return fragment, end < len(raw)


def json_text(value: Any) -> str:
    """稳定、可读的 JSON 序列化（中文不转义）。"""
    try:
        return json.dumps(value, ensure_ascii=False, indent=2, default=str)
    except (TypeError, ValueError):
        return str(value)


def pagination(page: int, page_size: int, total: int) -> McpPagination:
    return McpPagination(
        page=page,
        page_size=page_size,
        total=total,
        has_more=page * page_size < total,
    )


def web_url(path: str) -> str | None:
    """拼接平台 Web 端直达链接；未配置基址时返回 None。"""
    base = (settings.report_base_url or "").strip().rstrip("/")
    if not base:
        return None
    if not path.startswith("/"):
        path = f"/{path}"
    return f"{base}{path}"


def trace_web_url(execution_id: int) -> str | None:
    return web_url(f"/trace?execution={execution_id}")


def resource_ref(
    uri: str, name: str, mime_type: str = "application/json"
) -> McpResourceRef:
    return McpResourceRef(uri=uri, name=name, mime_type=mime_type)


def as_call_result(result: McpToolResult) -> CallToolResult:
    """把统一结果转换为 MCP ``CallToolResult``（含 ResourceLink 内容块）。"""
    payload = result.model_dump(mode="json", exclude_none=True)
    content: list[Any] = [
        TextContent(
            type="text",
            text=json_text(payload),
        )
    ]
    for ref in result.resource_links:
        content.append(
            ResourceLink(
                type="resource_link",
                uri=ref.uri,
                name=ref.name,
                mimeType=ref.mime_type,
            )
        )
    return CallToolResult(
        content=content,
        structuredContent=payload,
        isError=not result.ok,
    )


def error_result(
    exc: BackendError,
    *,
    summary: str | None = None,
    hints: list[str] | None = None,
) -> McpToolResult:
    """把后端错误包装为结构化失败结果。"""
    return McpToolResult(
        ok=False,
        summary=summary or f"操作失败：{exc.message}",
        error=McpErrorDetail(
            code=exc.code,
            status_code=exc.status_code,
            message=exc.message,
            hint=exc.hint,
        ),
        hints=hints or [],
    )


def unexpected_error(
    exc: Exception,
    *,
    summary: str = "操作失败",
) -> McpToolResult:
    """兜底异常：服务端记录完整堆栈，客户端只看到通用提示与异常类名。"""
    logger.exception("MCP 工具执行未预期异常: %s", type(exc).__name__)
    return McpToolResult(
        ok=False,
        summary=summary,
        error=McpErrorDetail(
            code="INTERNAL_ERROR",
            status_code=500,
            message=f"内部错误（{type(exc).__name__}），详情请联系管理员查看服务端日志",
            hint="请稍后重试；若持续失败请查看服务端日志",
        ),
    )


# ----------------------------------------------------------------------
# Trace 精简
# ----------------------------------------------------------------------
_RAW_TURN_FIELDS = ("request_payload", "response_raw", "raw_db_data", "rendered_prompt")
_RAW_DETAIL_FIELDS = ("raw_request_response",)
_RAW_JUDGE_FIELDS = ("judge_prompt", "raw_response")


def compact_trace(
    detail: dict[str, Any],
    *,
    include_snapshot: bool = False,
    include_judge_prompts: bool = False,
) -> dict[str, Any]:
    """裁剪执行详情中的重字段，避免整份报文撑爆模型上下文。

    原始请求 / 响应请通过 ``get_execution_raw_excerpt`` 分页读取。
    """
    compacted = dict(detail)
    for field in _RAW_DETAIL_FIELDS:
        compacted.pop(field, None)
    if not include_snapshot:
        compacted.pop("case_snapshot", None)
    turns = compacted.get("turns")
    if isinstance(turns, list):
        cleaned_turns = []
        for turn in turns:
            if isinstance(turn, dict):
                cleaned = {
                    key: value
                    for key, value in turn.items()
                    if key not in _RAW_TURN_FIELDS
                }
                cleaned_turns.append(cleaned)
            else:
                cleaned_turns.append(turn)
        compacted["turns"] = cleaned_turns
    if not include_judge_prompts:
        judges = compacted.get("judges")
        if isinstance(judges, list):
            cleaned_judges = []
            for judge in judges:
                if isinstance(judge, dict):
                    cleaned_judges.append(
                        {
                            key: value
                            for key, value in judge.items()
                            if key not in _RAW_JUDGE_FIELDS
                        }
                    )
                else:
                    cleaned_judges.append(judge)
            compacted["judges"] = cleaned_judges
    return compacted


def bounded_payload(
    data: Any, max_bytes: int
) -> tuple[Any, bool]:
    """若序列化后超过字节上限，则退化为「文本摘要」表示并标记截断。

    返回 (数据, 是否截断)。截断时数据是 ``{"excerpt": ...}`` 字典，
    保证 structuredContent 仍然是合法 JSON 且体量可控。
    """
    text = json_text(data)
    if len(text.encode("utf-8")) <= max_bytes:
        return data, False
    excerpt, truncated = truncate_utf8(text, max_bytes)
    return {"excerpt": excerpt, "note": "内容过大，已按字节上限截断"}, truncated
