"""WP-08 / P2-18：定时计划支持显式 IANA 时区。

Revision ID: b7d2e9f4a1c8
Revises: a9c4e2f7b1d8
Create Date: 2026-12-04 02:30:00.000000

背景：周期计划 ``schedule_time`` 只按服务器本地时间解释，跨时区浏览器提交的
时刻会触发偏移。新增可空列 ``batch_task.schedule_timezone``，``compute_next_run``
在该时区墙钟下计算候选时刻后换算回服务器本地时间。Expand-only 迁移。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b7d2e9f4a1c8"
down_revision: str | None = "a9c4e2f7b1d8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "batch_task",
        sa.Column(
            "schedule_timezone",
            sa.String(length=64),
            nullable=True,
            comment="schedule_time 所在的 IANA 时区；为空按服务器本地时间",
        ),
    )


def downgrade() -> None:
    op.drop_column("batch_task", "schedule_timezone")
