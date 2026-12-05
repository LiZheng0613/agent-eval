"""ARCH-007 扩展点 4：标准化 ``agent_hint`` 构造器。

外部推送 / WebSocket 帧 / MCP Prompt 统一使用同一结构，只携带脱敏指标、
资源 ID 与推荐工具，绝不包含用例请求报文、环境密码或 Cookie。
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

AGENT_HINT_SCHEMA_VERSION = 1


def build_agent_hint(
    *,
    event_uid: str,
    event_type: str,
    project_id: int | None = None,
    project_code: str | None = None,
    domain_id: int | None = None,
    stage: str | None = None,
    resource_type: str | None = None,
    resource_id: str | int | None = None,
    metrics: dict[str, Any] | None = None,
    suggested_tools: Iterable[str] | None = None,
    suggested_prompt: str | None = None,
) -> dict[str, Any]:
    """构造标准 ``agent_hint`` 字典。"""
    return {
        "schema_version": AGENT_HINT_SCHEMA_VERSION,
        "event_uid": event_uid,
        "event_type": event_type,
        "project_id": project_id,
        "project_code": project_code,
        "domain_id": domain_id,
        "stage": stage,
        "resource_type": resource_type,
        "resource_id": None if resource_id is None else str(resource_id),
        "metrics": dict(metrics or {}),
        "suggested_tools": [str(item) for item in (suggested_tools or ())],
        "suggested_prompt": suggested_prompt,
    }


__all__ = ["AGENT_HINT_SCHEMA_VERSION", "build_agent_hint"]
