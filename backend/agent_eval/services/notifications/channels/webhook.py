"""内置 ``GENERIC_WEBHOOK`` 声明式通道。

支持 ``url`` / ``method`` / ``headers`` / ``signing_secret`` / ``bearer_token`` /
``body_template`` / ``timeout_seconds``；保存与发信前双阶段强制 SSRF 校验，
出站请求一律 ``follow_redirects=False``。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from datetime import datetime
from typing import Any, ClassVar

from agent_eval.core.net_guard import (
    assert_url_allowed,
    assert_url_syntax,
    safe_request_kwargs,
)
from agent_eval.services.notifications.channels.base import (
    ChannelSendContext,
    ChannelSendResult,
)
from agent_eval.services.notifications.channels.registry import (
    register_notification_channel,
)
from agent_eval.services.templating.engine import render_structure, render_text

_METHODS = ("POST", "PUT")


@register_notification_channel
class GenericWebhookChannel:
    """通用 HTTP Webhook：声明式模板 + HMAC-SHA256 签名。"""

    channel_type: ClassVar[str] = "GENERIC_WEBHOOK"
    display_name: ClassVar[str] = "通用 Webhook"
    config_schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "required": ["url"],
        "properties": {
            "url": {
                "type": "string",
                "title": "目标地址",
                "format": "uri",
                "description": "仅允许 http:// / https://，保存与发送前均做 SSRF 校验",
            },
            "method": {
                "type": "string",
                "title": "请求方法",
                "enum": list(_METHODS),
                "default": "POST",
            },
            "headers": {
                "type": "object",
                "title": "自定义请求头",
                "additionalProperties": {"type": "string"},
            },
            "signing_secret": {
                "type": "string",
                "title": "HMAC 签名密钥",
                "x-secret": True,
            },
            "bearer_token": {
                "type": "string",
                "title": "Bearer 令牌",
                "x-secret": True,
            },
            "body_template": {
                "title": "请求体模板",
                "description": "留空发送标准 JSON 信封；填写时经 Jinja2 沙箱渲染，可引用 event.* / recipient.* / agent_hint.*",
                "anyOf": [{"type": "object"}, {"type": "string"}],
            },
            "timeout_seconds": {
                "type": "number",
                "title": "超时（秒）",
                "minimum": 1,
                "maximum": 15,
                "default": 5.0,
            },
        },
    }

    def validate_config(self, config: dict[str, Any]) -> dict[str, Any]:
        result = dict(config or {})
        url = str(result.get("url") or "").strip()
        assert_url_syntax(url, field="Webhook url")
        result["url"] = url
        method = str(result.get("method") or "POST").upper()
        if method not in _METHODS:
            raise ValueError("Webhook method 仅支持 POST / PUT")
        result["method"] = method
        timeout = float(result.get("timeout_seconds") or 5.0)
        result["timeout_seconds"] = min(15.0, max(1.0, timeout))
        headers = result.get("headers")
        if headers is not None and not isinstance(headers, dict):
            raise ValueError("Webhook headers 必须是对象")
        if isinstance(headers, dict):
            # N-08：header 值必须是字符串或可安全字符串化的标量；容器 / None
            # 一律拒绝，避免敏感鉴权头被静默丢弃后请求缺鉴权。
            normalized_headers: dict[str, str] = {}
            for key, value in headers.items():
                header_key = str(key).strip()
                if not header_key:
                    raise ValueError("Webhook headers 键必须是非空字符串")
                if isinstance(value, str):
                    normalized_headers[header_key] = value
                elif isinstance(value, (int, float, bool)):
                    normalized_headers[header_key] = str(value)
                else:
                    raise ValueError(
                        f"Webhook headers.{header_key} 必须是字符串或标量"
                    )
            result["headers"] = normalized_headers
        return result

    @staticmethod
    def _variables(ctx: ChannelSendContext) -> dict[str, Any]:
        event = ctx.event
        return {
            "event": {
                "event_uid": event.event_uid,
                "event_type": event.event_type,
                "category": event.category,
                "level": event.level,
                "title": event.title,
                "message": event.message,
                "created_at": event.created_at.isoformat() if event.created_at else "",
                "project_id": event.project_id,
                "project_code": event.project_code,
                "domain_id": event.domain_id,
                "stage": event.stage,
                "resource_type": event.resource_type,
                "resource_id": event.resource_id,
                "actor_username": event.actor_username,
                "payload": dict(event.payload or {}),
            },
            "agent_hint": dict(ctx.agent_hint or {}),
            "recipient": {
                "user_id": ctx.recipient_user_id,
                "username": ctx.recipient_username,
                "display_name": ctx.recipient_username,
            },
        }

    def _default_envelope(self, ctx: ChannelSendContext) -> dict[str, Any]:
        event = ctx.event
        return {
            "schema_version": 1,
            "event_uid": event.event_uid,
            "event_type": event.event_type,
            "category": event.category,
            "level": event.level,
            "title": event.title,
            "message": event.message,
            "project": {
                "id": event.project_id,
                "code": event.project_code,
                "stage": event.stage,
            },
            "agent_hint": dict(ctx.agent_hint or {}),
        }

    def _render_body(self, ctx: ChannelSendContext) -> tuple[Any, bytes]:
        template = ctx.config.get("body_template")
        if not template:
            body: Any = self._default_envelope(ctx)
            raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode(
                "utf-8"
            )
            return body, raw
        variables = self._variables(ctx)
        if isinstance(template, (dict, list)):
            body = render_structure(template, variables)
            raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode(
                "utf-8"
            )
            return body, raw
        text, _missing = render_text(str(template), variables)
        try:
            body = json.loads(text)
            raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode(
                "utf-8"
            )
            return body, raw
        except (TypeError, ValueError):
            return None, str(text).encode("utf-8")

    def _render_headers(self, ctx: ChannelSendContext) -> dict[str, str]:
        raw = ctx.config.get("headers") or {}
        if not isinstance(raw, dict):
            return {}
        rendered = render_structure(raw, self._variables(ctx))
        return {str(key): str(value) for key, value in rendered.items()}

    async def send(self, ctx: ChannelSendContext) -> ChannelSendResult:
        url = str(ctx.config.get("url") or "").strip()
        try:
            assert_url_syntax(url, field="Webhook url")
            await assert_url_allowed(url, field="Webhook url")
        except Exception as exc:
            return ChannelSendResult(
                ok=False,
                error_message=f"SSRF 校验失败: {exc}",
                retryable=False,
            )

        method = str(ctx.config.get("method") or "POST").upper()
        body, raw = self._render_body(ctx)
        headers = self._render_headers(ctx)
        headers.setdefault("Content-Type", "application/json")
        headers.setdefault("User-Agent", "AgentEval-Notification/1.0")
        bearer = ctx.config.get("bearer_token")
        if bearer:
            headers["Authorization"] = f"Bearer {bearer}"

        signing_secret = ctx.config.get("signing_secret")
        if signing_secret:
            timestamp = str(int(time.time()))
            digest = hmac.new(
                str(signing_secret).encode("utf-8"),
                timestamp.encode("ascii") + b"." + raw,
                hashlib.sha256,
            ).hexdigest()
            headers["X-AgentEval-Timestamp"] = timestamp
            headers["X-AgentEval-Signature"] = f"sha256={digest}"

        timeout = float(ctx.config.get("timeout_seconds") or ctx.timeout_seconds or 5.0)
        # 共享 http_client 由分发器用 safe_client_kwargs 构造（已含守卫传输）；
        # 这里只需要请求级参数（transport / trust_env 不能按请求传入）。
        kwargs = safe_request_kwargs(timeout=timeout)
        try:
            if body is None:
                response = await ctx.http_client.request(
                    method,
                    url,
                    content=raw,
                    headers=headers,
                    **kwargs,
                )
            else:
                response = await ctx.http_client.request(
                    method,
                    url,
                    json=body,
                    headers=headers,
                    **kwargs,
                )
        except Exception as exc:
            return ChannelSendResult(
                ok=False, error_message=f"请求失败: {type(exc).__name__}", retryable=True
            )
        status = int(response.status_code)
        if 200 <= status < 300:
            return ChannelSendResult(ok=True, http_status=status)
        return ChannelSendResult(
            ok=False,
            http_status=status,
            error_message=f"HTTP {status}",
            retryable=status >= 500 or status == 429,
        )


def make_snapshot_created_at(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


__all__ = ["GenericWebhookChannel"]
