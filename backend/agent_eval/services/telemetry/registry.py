"""TelemetryProvider 插件注册表（ARCH-006 §5.2）。"""

from __future__ import annotations

from typing import Any

from agent_eval.core.exceptions import ValidationError
from agent_eval.services.telemetry.base import BaseTelemetryProvider

_PROVIDERS: dict[str, type] = {}


def register_telemetry_provider(cls: type) -> type:
    """注册 ``provider_type`` 唯一的插件类，返回原类以支持装饰器语法。"""
    provider_type = str(getattr(cls, "provider_type", "") or "").strip()
    if not provider_type:
        raise ValueError("TelemetryProvider 插件必须声明 provider_type")
    if provider_type in _PROVIDERS and _PROVIDERS[provider_type] is not cls:
        raise ValueError(f"TelemetryProvider 插件类型重复注册: {provider_type}")
    _PROVIDERS[provider_type] = cls
    return cls


def get_provider_class(provider_type: str) -> type | None:
    return _PROVIDERS.get(str(provider_type or "").strip())


def create_telemetry_provider(
    provider_type: str, config: dict[str, Any] | None = None
) -> BaseTelemetryProvider:
    cls = get_provider_class(provider_type)
    if cls is None:
        raise ValidationError(f"未注册的 TelemetryProvider 类型: {provider_type}")
    try:
        instance = cls(config or {})
    except TypeError:
        instance = cls()
    return instance  # type: ignore[return-value]


def list_provider_schemas() -> list[dict[str, Any]]:
    """返回全部已注册插件的元数据，供前端动态渲染参数表单。"""
    return [
        {
            "provider_type": provider_type,
            "display_name": str(getattr(cls, "display_name", provider_type)),
            "config_schema": getattr(cls, "config_schema", {}) or {},
        }
        for provider_type, cls in sorted(_PROVIDERS.items())
    ]


def registered_provider_types() -> set[str]:
    return set(_PROVIDERS)


def _ensure_builtin_registered() -> None:
    # 延迟导入，避免插件导入注册表时循环依赖
    from agent_eval.services.telemetry import generic_http

    cls = generic_http.GenericHttpTelemetryProvider
    _PROVIDERS.setdefault(str(cls.provider_type), cls)


def _discover_plugins() -> None:
    # P2-13：自动发现 plugins/ 目录下声明的插件，文档指引「新建文件即生效」。
    from agent_eval.services.telemetry import plugins

    plugins.load_plugins()


_ensure_builtin_registered()
_discover_plugins()


__all__ = [
    "create_telemetry_provider",
    "get_provider_class",
    "list_provider_schemas",
    "register_telemetry_provider",
    "registered_provider_types",
]
