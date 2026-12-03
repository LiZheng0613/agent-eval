"""WP-01 / P1-02：单用例重试请求记录触发前的任务状态。

Revision ID: e3b1d7f5a9c2
Revises: d8e4a1f2c9b0
Create Date: 2026-12-03 23:30:00.000000

背景：队列路径 ``finalize_task`` 仅以「活跃执行归零」判定 COMPLETED，
对「ABORTED 任务仅重试部分用例」会伪造 COMPLETED 并误派生下一轮。
新增可空列 ``case_retry_request.origin_task_status`` 记录重试触发前的
``batch_task.status``，收口时复用 ``resolve_case_retry_outcome`` 保留原终态。

Expand-only 迁移，可安全回滚（drop column）。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e3b1d7f5a9c2"
down_revision: str | None = "d8e4a1f2c9b0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "case_retry_request",
        sa.Column(
            "origin_task_status",
            sa.String(length=16),
            nullable=True,
            comment="重试触发前的 batch_task.status",
        ),
    )


def downgrade() -> None:
    op.drop_column("case_retry_request", "origin_task_status")
