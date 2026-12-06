"""ARCH-007 通道注册表、Schema 导出与插件自动发现。"""

from __future__ import annotations

import importlib
import os
import pkgutil
from typing import Any

from billing_qa.core.logging import get_logger
from billing_qa.services.notifications.channels.base import BaseNotificationChannel

logger = get_logger(__name__)

_CHANNELS: dict[str, BaseNotificationChannel] = {}
_PLUGINS_LOADED = False


def register_notification_channel(
    cls: type[BaseNotificationChannel] | BaseNotificationChannel,
):
    """注册通道（可作类装饰器）；返回原对象。"""
    instance = cls() if isinstance(cls, type) else cls
    key = str(getattr(instance, "channel_type", "") or "").strip()
    if not key:
        raise ValueError("通道插件必须声明 channel_type")
    _CHANNELS[key] = instance
    return cls


def get_notification_channel(channel_type: str) -> BaseNotificationChannel | None:
    load_channels()
    return _CHANNELS.get(str(channel_type or "").strip())


def channel_types() -> list[str]:
    load_channels()
    return sorted(_CHANNELS)


def channel_catalog() -> list[dict[str, Any]]:
    """前端动态表单数据源：通道类型、展示名与 JSON Schema。"""
    load_channels()
    return [
        {
            "channel_type": item.channel_type,
            "display_name": item.display_name,
            "config_schema": item.config_schema,
        }
        for item in sorted(_CHANNELS.values(), key=lambda channel: channel.channel_type)
    ]


def _load_plugins_package() -> None:
    try:
        from billing_qa.services.notifications.channels import plugins as plugins_pkg

        for module_info in pkgutil.iter_modules(plugins_pkg.__path__):
            if module_info.name.startswith("_"):
                continue
            try:
                importlib.import_module(
                    f"{plugins_pkg.__name__}.{module_info.name}"
                )
            except Exception:
                logger.exception("通知通道插件加载失败: %s", module_info.name)
    except Exception:
        logger.exception("通知通道插件目录初始化失败")


def _load_external_modules() -> None:
    raw = os.getenv("NOTIFICATION_PLUGIN_MODULES", "")
    for module_path in (item.strip() for item in raw.split(",") if item.strip()):
        try:
            importlib.import_module(module_path)
        except Exception:
            logger.exception("NOTIFICATION_PLUGIN_MODULES 加载失败: %s", module_path)


def load_channels() -> None:
    """首次调用时导入内置通道、``plugins/`` 目录与外部扩展包。"""
    global _PLUGINS_LOADED
    if _PLUGINS_LOADED:
        return
    _PLUGINS_LOADED = True
    # 内置 GENERIC_WEBHOOK：导入即注册。
    importlib.import_module("billing_qa.services.notifications.channels.webhook")
    _load_plugins_package()
    _load_external_modules()


def reset_channel_registry() -> None:
    """测试辅助：清空后允许重新发现。"""
    global _PLUGINS_LOADED
    _CHANNELS.clear()
    _PLUGINS_LOADED = False


load_channels()


__all__ = [
    "channel_catalog",
    "channel_types",
    "get_notification_channel",
    "load_channels",
    "register_notification_channel",
    "reset_channel_registry",
]
