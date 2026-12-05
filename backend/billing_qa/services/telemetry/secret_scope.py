"""运行期密钥收集：环境 / 绑定声明 / 底座配置与阶段 B 冷盘临时密钥（P1-05）。

本模块只做「值集合」收集，不负责写盘。阶段 A 的执行器与阶段 B 的 cron 调度
共用同一套规则，确保异步回填时也能拿到与环境 API、同步轨道一致的脱敏值。
"""

from __future__ import annotations

from typing import Any

from billing_qa.core.crypto import decrypt_value
from billing_qa.core.secret_masker import (
    is_placeholder,
    is_sensitive_key,
    is_template_reference,
)
from billing_qa.models.environment import Environment
from billing_qa.models.telemetry_provider import TelemetryProvider


def collect_sensitive_literals(node: Any, out: set[str], *, depth: int = 0) -> None:
    """递归收集敏感键名下的明文字面量（排除 ``{{var}}`` 与 ``***``）。"""
    if depth > 16:
        return
    if isinstance(node, dict):
        for key, value in node.items():
            if (
                is_sensitive_key(key)
                and isinstance(value, str)
                and value.strip()
                and not is_template_reference(value)
                and not is_placeholder(value)
            ):
                out.add(value)
            collect_sensitive_literals(value, out, depth=depth + 1)
    elif isinstance(node, list):
        for item in node:
            collect_sensitive_literals(item, out, depth=depth + 1)


def collect_cookie_literals(
    node: Any,
    out: set[str],
    *,
    is_cookie_map: bool = False,
) -> None:
    """仅从已知 Cookie 层级收集字面量（P2-26：绝不递归扫描 body/extract 同名业务字段）。

    支持三种结构：
    * ``pre_hooks[*].cookies`` / ``pre_hook.cookies``；
    * 步骤级 ``cookies_template``；
    * 主对话 ``cookies_template`` 映射本身。
    """
    if is_cookie_map:
        if isinstance(node, dict):
            _add_cookie_values(node, out)
        return
    if isinstance(node, list):
        for item in node:
            if isinstance(item, dict) and isinstance(item.get("cookies"), dict):
                _add_cookie_values(item["cookies"], out)
        return
    if isinstance(node, dict):
        if isinstance(node.get("cookies"), dict):
            _add_cookie_values(node["cookies"], out)
        if isinstance(node.get("cookies_template"), dict):
            _add_cookie_values(node["cookies_template"], out)


def _add_cookie_values(mapping: dict[str, Any], out: set[str]) -> None:
    for value in mapping.values():
        if (
            isinstance(value, str)
            and value.strip()
            and not is_template_reference(value)
            and not is_placeholder(value)
        ):
            out.add(value)


def collect_environment_secret_values(env: Environment) -> set[str]:
    """环境全部已解密密钥值 + 模板敏感字面量 + Cookie 字面量。"""
    values: set[str] = set()
    for item in env.variables or []:
        if item.is_secret and item.value_encrypted:
            plain = decrypt_value(item.value_encrypted)
            if plain:
                values.add(plain)
    for key in ("password_encrypted",):
        if (env.basic_auth or {}).get(key):
            plain = decrypt_value(env.basic_auth[key])
            if plain:
                values.add(plain)
    for key in (
        "client_key_encrypted",
        "key_password_encrypted",
        "ca_cert_encrypted",
        "client_cert_encrypted",
    ):
        if (env.mtls or {}).get(key):
            plain = decrypt_value(env.mtls[key])
            if plain:
                values.add(plain)
    collect_sensitive_literals(env.headers_template, values)
    collect_sensitive_literals(env.pre_hook, values)
    collect_sensitive_literals(env.pre_hooks, values)
    collect_cookie_literals(env.pre_hook, values)
    collect_cookie_literals(env.pre_hooks, values)
    collect_cookie_literals(env.cookies_template, values, is_cookie_map=True)
    collect_sensitive_literals(env.telemetry_binding, values)
    return values


def collect_binding_secret_values(binding: dict[str, Any] | None) -> set[str]:
    values: set[str] = set()
    collect_sensitive_literals(binding or {}, values)
    return values


def _collect_auth_values(node: Any, out: set[str], *, depth: int = 0) -> None:
    if depth > 16:
        return
    if isinstance(node, dict):
        for key, value in node.items():
            key_str = str(key)
            if key_str.endswith("_encrypted") and isinstance(value, str) and value:
                plain = decrypt_value(value)
                if plain:
                    out.add(plain)
            elif isinstance(value, str):
                if (
                    is_sensitive_key(key_str)
                    and value.strip()
                    and not is_template_reference(value)
                    and not is_placeholder(value)
                ):
                    out.add(value)
            elif isinstance(value, (dict, list)):
                _collect_auth_values(value, out, depth=depth + 1)
    elif isinstance(node, list):
        for item in node:
            _collect_auth_values(item, out, depth=depth + 1)


def collect_provider_secret_values(provider: TelemetryProvider | None) -> set[str]:
    """底座鉴权密文解密值 + ``collector_config`` 敏感键字面量。"""
    if provider is None:
        return set()
    values: set[str] = set()
    _collect_auth_values(provider.auth_config, values)
    collect_sensitive_literals(provider.collector_config, values)
    return values


__all__ = (
    "collect_binding_secret_values",
    "collect_cookie_literals",
    "collect_environment_secret_values",
    "collect_provider_secret_values",
    "collect_sensitive_literals",
)