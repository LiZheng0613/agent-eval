"""ARCH-006 §5.2：TelemetryProvider 插件目录自动发现。

把实现文件直接放入本目录并声明 ``@register_telemetry_provider`` 即可开箱即用，
无需修改 ``registry.py`` 或任何工厂代码。导入失败会记录日志但不会拖垮进程启动。
"""

from __future__ import annotations

import importlib
import pkgutil

from billing_qa.core.logging import get_logger

logger = get_logger(__name__)

_loaded = False


def load_plugins() -> None:
    """幂等导入本目录下所有非下划线开头的插件模块。"""
    global _loaded
    if _loaded:
        return
    _loaded = True
    for module_info in pkgutil.iter_modules(__path__):
        if module_info.name.startswith("_"):
            continue
        module_name = f"{__name__}.{module_info.name}"
        try:
            importlib.import_module(module_name)
        except Exception:
            logger.exception("加载 TelemetryProvider 插件失败 module=%s", module_name)


__all__ = ["load_plugins"]