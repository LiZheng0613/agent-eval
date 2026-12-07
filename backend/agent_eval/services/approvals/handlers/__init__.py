"""按 ``kind`` 路由到唯一业务 Handler。"""

from __future__ import annotations

from agent_eval.services.approvals.handlers.access import AccessHandler
from agent_eval.services.approvals.handlers.asset import AssetHandler
from agent_eval.services.approvals.handlers.base import (
    ApprovalDraft,
    ApprovalHandler,
    ReviewAction,
    canonical_hash,
    redact_payload,
)
from agent_eval.services.approvals.handlers.case_flow import CaseFlowHandler
from agent_eval.services.approvals.handlers.environment import EnvironmentHandler

_HANDLERS: tuple[ApprovalHandler, ...] = (
    AssetHandler(),
    EnvironmentHandler(),
    CaseFlowHandler(),
    AccessHandler(),
)


def handler_for(kind: str) -> ApprovalHandler:
    for handler in _HANDLERS:
        if kind in handler.kinds:
            return handler
    raise ValueError(f"未注册的审批类型: {kind}")


def all_handlers() -> tuple[ApprovalHandler, ...]:
    return _HANDLERS


__all__ = [
    "ApprovalDraft",
    "ApprovalHandler",
    "ReviewAction",
    "all_handlers",
    "canonical_hash",
    "handler_for",
    "redact_payload",
]
