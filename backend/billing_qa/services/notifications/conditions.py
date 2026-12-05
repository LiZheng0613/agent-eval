"""ARCH-007 扩展点 3：可插拔订阅条件评估器 SPI。

订阅矩阵行级 ``condition_config`` 形如 ``{"pass_rate_below": 95.0, "levels": ["warning"]}``，
按注册表逐项评估；未注册的条件键默认放行（向前兼容），显式 ``enabled=False`` 直接拒绝。
"""

from __future__ import annotations

from typing import Any, ClassVar, Protocol, runtime_checkable


@runtime_checkable
class BaseSubscriptionCondition(Protocol):
    """条件评估器协议：每个实现只负责一个 ``condition_key``。"""

    condition_key: ClassVar[str]
    display_name: ClassVar[str]
    value_schema: ClassVar[dict[str, Any]]

    def matches(self, event: Any, threshold: Any) -> bool: ...


_CONDITIONS: dict[str, BaseSubscriptionCondition] = {}


def register_condition(cls: type[BaseSubscriptionCondition] | BaseSubscriptionCondition):
    """注册条件评估器（可作类装饰器）；返回原对象。"""
    instance = cls() if isinstance(cls, type) else cls
    key = str(getattr(instance, "condition_key", "") or "").strip()
    if not key:
        raise ValueError("条件评估器必须声明 condition_key")
    _CONDITIONS[key] = instance
    return cls


def get_condition(key: str) -> BaseSubscriptionCondition | None:
    return _CONDITIONS.get(key)


def condition_catalog() -> list[dict[str, Any]]:
    return [
        {
            "condition_key": item.condition_key,
            "display_name": item.display_name,
            "value_schema": item.value_schema,
        }
        for item in sorted(_CONDITIONS.values(), key=lambda condition: condition.condition_key)
    ]


def evaluate_conditions(condition_config: dict[str, Any] | None, event: Any) -> bool:
    """评估订阅行条件；空配置放行，未注册键放行，任一已知条件不满足即拒绝。"""
    if not condition_config:
        return True
    if condition_config.get("enabled") is False:
        return False
    for key, threshold in condition_config.items():
        if key == "enabled":
            continue
        condition = _CONDITIONS.get(str(key))
        if condition is None:
            continue
        try:
            if not condition.matches(event, threshold):
                return False
        except Exception:
            # 条件评估异常按不匹配处理，绝不阻断事件主链路。
            return False
    return True


def _payload(event: Any) -> dict[str, Any]:
    value = getattr(event, "payload", None)
    return value if isinstance(value, dict) else {}


@register_condition
class PassRateBelowCondition:
    condition_key = "pass_rate_below"
    display_name = "通过率低于 (%)"
    value_schema: ClassVar[dict[str, Any]] = {"type": "number", "minimum": 0, "maximum": 100}

    def matches(self, event: Any, threshold: Any) -> bool:
        pass_rate = _payload(event).get("pass_rate")
        if pass_rate is None:
            return False
        return float(pass_rate) < float(threshold)


@register_condition
class MinFailCountCondition:
    condition_key = "min_fail_count"
    display_name = "失败用例数至少"
    value_schema: ClassVar[dict[str, Any]] = {"type": "integer", "minimum": 0}

    def matches(self, event: Any, threshold: Any) -> bool:
        failed = _payload(event).get("failed_count")
        if failed is None:
            failed = _payload(event).get("fail_count")
        if failed is None:
            return False
        return int(failed) >= int(threshold)


@register_condition
class LevelsCondition:
    condition_key = "levels"
    display_name = "告警级别命中"
    value_schema: ClassVar[dict[str, Any]] = {
        "type": "array",
        "items": {"type": "string", "enum": ["info", "success", "warning", "error"]},
    }

    def matches(self, event: Any, threshold: Any) -> bool:
        if not isinstance(threshold, (list, tuple, set, frozenset)):
            threshold = [threshold]
        allowed = {str(item).lower() for item in threshold}
        return str(getattr(event, "level", "info")).lower() in allowed


__all__ = [
    "BaseSubscriptionCondition",
    "condition_catalog",
    "evaluate_conditions",
    "get_condition",
    "register_condition",
]
