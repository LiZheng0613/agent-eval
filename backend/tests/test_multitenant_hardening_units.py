"""多租户加固的轻量回归：上下文复位与通知渲染分支。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from agent_eval.core import context as ctx
from agent_eval.db.session import temporary_bypass_rls
from agent_eval.models.user import SysAuditLog
from agent_eval.services.notifications import _project


class _FlakySession:
    """首次 set_config 成功、退出复位时模拟事务已 aborted 的会话。"""

    bind = None

    def __init__(self) -> None:
        self.calls = 0

    async def execute(self, *_args: Any, **_kwargs: Any) -> None:
        self.calls += 1
        if self.calls >= 2:
            raise RuntimeError("InFailedSqlTransaction")


@pytest.mark.asyncio
async def test_temporary_bypass_resets_context_and_keeps_original_error() -> None:
    with ctx.project_context(
        7, "DEV", domain_id=3, can_write_domain=True
    ):
        session = _FlakySession()
        with pytest.raises(ValueError, match="business error"):
            async with temporary_bypass_rls(session):  # type: ignore[arg-type]
                raise ValueError("business error")

        # 退出后必须恢复到进入前的上下文，而不是残留 bypass。
        assert ctx.current_project_id_var.get() == 7
        assert ctx.current_domain_id_var.get() == 3
        assert ctx.rls_bypass_var.get() is False
        assert ctx.can_write_domain_var.get() is True
        assert session.calls >= 2


def test_prompt_version_created_notification_is_rendered() -> None:
    row = SysAuditLog(
        id=1,
        action="prompt:version_created",
        actor_username="alice",
        resource="prompt_template",
        resource_id="9",
        detail={"code": "SYS_JUDGE", "version": 3},
        created_at=datetime.now(),
    )
    item = _project(row)
    assert item is not None
    assert item.title == "Prompt 新版本已发布"
    assert "SYS_JUDGE" in item.message and "v3" in item.message
