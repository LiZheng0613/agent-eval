"""数据清理接口 Schema。"""

from __future__ import annotations

from pydantic import BaseModel


class CleanupRunRequest(BaseModel):
    dry_run: bool | None = None
    categories: list[str] | None = None
