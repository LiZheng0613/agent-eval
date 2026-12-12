"""工具返回值与二次确认文案的项目回显（MCP-05 / MCP-06）。

Agent 与用户需要从每一次工具返回中确认「这条数据属于哪个项目」。项目名称 / 编码
按 ``project`` 维度的缓存纪元做短期缓存，避免每次工具调用都新增一次数据库查询。
"""

from __future__ import annotations

import contextlib
from typing import Any

from agent_eval.core.context import mcp_last_effective_project_var

_ECHO_DOMAIN = "project_echo"


async def project_echo(project_id: int | None = None) -> dict[str, Any] | None:
    """返回 ``{"id", "code", "name"}``；无生效项目时返回 ``None``。

    ``project_id`` 省略时取本次工具调用的生效项目（``mcp_last_effective_project_var``，
    在 ``project_scope`` 作用域内外均可读取）。
    缓存或数据库不可用时降级为只回显 ``id``，绝不因回显失败让工具调用报错。
    """
    pid = mcp_last_effective_project_var.get() if project_id is None else project_id
    if pid is None:
        return None
    pid = int(pid)
    try:
        from agent_eval.core.cache import read_cache
        from agent_eval.core.config import settings

        epoch = await read_cache.get_epoch("p", pid)
        cache_key = f"cache:mcp:project:{pid}:v{epoch}"
        cached = await read_cache.get_json(cache_key, domain=_ECHO_DOMAIN)
        if (
            isinstance(cached, dict)
            and isinstance(cached.get("id"), int)
            and isinstance(cached.get("code"), str)
        ):
            return {"id": pid, "code": str(cached["code"]), "name": str(cached.get("name") or "")}
        from sqlalchemy import select

        from agent_eval.db.session import open_bypass_session
        from agent_eval.models.workspace import Project

        async with open_bypass_session() as db:
            row = (
                await db.execute(
                    select(Project.id, Project.code, Project.name).where(Project.id == pid)
                )
            ).first()
        if row is None:
            return {"id": pid}
        echo = {"id": int(row.id), "code": str(row.code), "name": str(row.name or "")}
        # 缓存写失败只影响性能，不影响回显结果
        with contextlib.suppress(Exception):
            await read_cache.set_json(
                cache_key, echo, ttl=max(30, int(settings.cache_authz_ttl_seconds))
            )
        return echo
    except Exception:
        # 无数据库 / 无缓存的纯逻辑场景：只回显 id
        return {"id": pid}


def project_prefix(echo: dict[str, Any] | None) -> str:
    """把项目回显拼成二次确认文案前缀：``[项目: 名称 (code)] ``。"""
    if not echo:
        return ""
    name = str(echo.get("name") or "").strip()
    code = str(echo.get("code") or "").strip()
    label = " ".join(part for part in (name, f"({code})" if code else "") if part)
    return f"[项目: {label or echo.get('id')}] "


__all__ = ["project_echo", "project_prefix"]
