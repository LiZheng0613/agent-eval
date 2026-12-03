"""环境变量占位符渲染与密钥脱敏。"""

from __future__ import annotations

import re
from typing import Any

_PLACEHOLDER_RE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")
REDACTED = "***REDACTED***"


def render_env_placeholders(value: Any, env_vars: dict[str, str]) -> Any:
    """递归替换字符串中的 ``{{VAR_NAME}}``。"""
    if isinstance(value, str):
        return _PLACEHOLDER_RE.sub(
            lambda match: str(env_vars.get(match.group(1), match.group(0))), value
        )
    if isinstance(value, dict):
        return {
            render_env_placeholders(key, env_vars): render_env_placeholders(
                item, env_vars
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [render_env_placeholders(item, env_vars) for item in value]
    if isinstance(value, tuple):
        return tuple(render_env_placeholders(item, env_vars) for item in value)
    return value


def find_placeholder_names(value: Any) -> set[str]:
    """递归收集 ``{{VAR_NAME}}`` 中出现的变量名。"""
    if isinstance(value, str):
        return set(_PLACEHOLDER_RE.findall(value))
    if isinstance(value, dict):
        names: set[str] = set()
        for key, item in value.items():
            names |= find_placeholder_names(key)
            names |= find_placeholder_names(item)
        return names
    if isinstance(value, (list, tuple)):
        names: set[str] = set()
        for item in value:
            names |= find_placeholder_names(item)
        return names
    return set()


def redact_secrets(value: Any, secrets: set[str] | frozenset[str]) -> Any:
    """递归把已知密钥值替换为 ``***REDACTED***``，用于 Trace/日志落盘。"""
    cleaned = {str(item) for item in secrets if item and len(str(item)) >= 4}
    if not cleaned:
        return value
    if isinstance(value, str):
        result = value
        for secret in sorted(cleaned, key=len, reverse=True):
            result = result.replace(secret, REDACTED)
        return result
    if isinstance(value, dict):
        return {
            redact_secrets(key, cleaned): redact_secrets(item, cleaned)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact_secrets(item, cleaned) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_secrets(item, cleaned) for item in value)
    return value
