"""按数据源配置创建执行器实例。"""

from __future__ import annotations

import json
from typing import Any

from billing_qa.core.crypto import decrypt_value
from billing_qa.core.net_guard import assert_url_syntax
from billing_qa.models.enums import DataSourceKind
from billing_qa.services.capability.executors.base import (
    BaseCapabilityExecutor,
    CapabilityExecutorError,
)
from billing_qa.services.capability.executors.cypher_tool import CypherToolExecutor
from billing_qa.services.capability.placeholders import (
    find_placeholder_names,
    render_env_placeholders,
)


def build_executor(
    source: Any, *, transport: Any = None, env_vars: dict[str, str] | None = None
) -> BaseCapabilityExecutor:
    """``source`` 可以是 DataSource ORM 对象或等价 dict。"""
    variables = env_vars or {}
    kind = str(_field(source, "kind") or DataSourceKind.CYPHER_TOOL)
    raw_endpoint = str(_field(source, "endpoint_url") or "").strip()
    raw_auth = _decode_auth(_field(source, "auth_config"))
    missing = find_placeholder_names(raw_endpoint) | find_placeholder_names(raw_auth)
    missing -= set(variables)
    if missing:
        raise CapabilityExecutorError(
            "缺少环境变量: " + "、".join(sorted(missing)),
            code="MISSING_ENV_VAR",
            status_code=400,
        )
    endpoint = render_env_placeholders(raw_endpoint, variables)
    if not endpoint:
        raise CapabilityExecutorError(
            "数据源未配置 endpoint_url", code="INVALID_REQUEST", status_code=422
        )
    # P0-04：保存 / 执行前同步快速校验（非法 scheme、嵌入凭据、IP 字面量命中禁网段）
    assert_url_syntax(endpoint, field="endpoint_url")
    auth = render_env_placeholders(raw_auth, variables)
    headers: dict[str, str] | None = None
    if isinstance(auth, dict):
        raw_headers = auth.get("headers")
        if isinstance(raw_headers, dict):
            headers = {str(k): str(v) for k, v in raw_headers.items() if k}
        elif auth.get("header") and auth.get("value") is not None:
            # 兼容运营台提示格式 {"header": "X-API-Key", "value": "..."}
            headers = {str(auth["header"]).strip(): str(auth["value"])}
    if kind == DataSourceKind.CYPHER_TOOL or kind == "CYPHER_TOOL":
        return CypherToolExecutor(
            endpoint,
            timeout_seconds=float(_field(source, "timeout_seconds") or 10.0),
            max_rows=int(_field(source, "max_rows") or 200),
            headers=headers,
            transport=transport,
        )
    raise CapabilityExecutorError(
        f"暂不支持的数据源类型: {kind}", code="INVALID_REQUEST", status_code=422
    )


def _field(source: Any, name: str) -> Any:
    if isinstance(source, dict):
        return source.get(name)
    return getattr(source, name, None)


def _decode_auth(raw: Any) -> dict[str, Any]:
    """兼容历史明文 dict 与应用层加密后的 JSON 字符串。"""
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            data = json.loads(decrypt_value(raw) or "{}")
        except (json.JSONDecodeError, TypeError):
            return {}
        return data if isinstance(data, dict) else {}
    return {}
