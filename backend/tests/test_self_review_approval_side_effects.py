"""自审缺陷回归：审批通过后的缓存刷新失败不得把成功审批变 500。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from agent_eval.core.cache import read_cache
from agent_eval.models.enums import ApprovalKind
from agent_eval.services.approvals.service import ApprovalService


def _row() -> SimpleNamespace:
    return SimpleNamespace(
        id=1,
        kind=ApprovalKind.JOIN_PROJECT.value,
        requested_by_id=2,
        target_project_id=3,
        target_domain_id=4,
    )


async def test_after_membership_change_swallows_cache_backend_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2 修复：Redis 刷新失败不得让已提交的审批回报 500。"""
    from agent_eval.services.workspaces import onboarding

    async def _fake_sync(*_args: Any, **_kwargs: Any) -> int:
        return 0

    async def _boom(*_args: Any, **_kwargs: Any) -> int:
        raise RuntimeError("redis down")

    monkeypatch.setattr(onboarding, "sync_tokens_after_membership_change", _fake_sync)
    monkeypatch.setattr(read_cache, "bump_epoch", _boom)
    # 不抛异常即视为通过；_notify_decided 在调用方仍会继续执行。
    await ApprovalService()._after_membership_change(None, _row())  # type: ignore[arg-type]


async def test_after_membership_change_does_not_swallow_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_eval.services.workspaces import onboarding

    async def _fake_sync(*_args: Any, **_kwargs: Any) -> int:
        return 0

    async def _cancel(*_args: Any, **_kwargs: Any) -> int:
        raise asyncio.CancelledError

    monkeypatch.setattr(onboarding, "sync_tokens_after_membership_change", _fake_sync)
    monkeypatch.setattr(read_cache, "bump_epoch", _cancel)
    with pytest.raises(asyncio.CancelledError):
        await ApprovalService()._after_membership_change(None, _row())  # type: ignore[arg-type]

    async def _sync_cancel(*_args: Any, **_kwargs: Any) -> int:
        raise asyncio.CancelledError

    monkeypatch.setattr(onboarding, "sync_tokens_after_membership_change", _sync_cancel)
    with pytest.raises(asyncio.CancelledError):
        await ApprovalService()._after_membership_change(None, _row())  # type: ignore[arg-type]