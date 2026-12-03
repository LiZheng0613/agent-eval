"""WP-05 / P1-03：执行记录新增退避生效时间 not_before。

Revision ID: a9c4e2f7b1d8
Revises: f4a2c8d1e6b7
Create Date: 2026-12-04 00:10:00.000000

背景：队列路径 ``enqueue_retry_if_needed`` 立即写 QUEUED，``batch_task.retry_backoff_seconds``
静默失效。新增可空列 ``execution_record.not_before``：自动重试行在 ``now + backoff``
之前不会被 ``claim_batch`` 认领。Expand-only 迁移。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a9c4e2f7b1d8"
down_revision: str | None = "f4a2c8d1e6b7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "execution_record",
        sa.Column(
            "not_before",
            sa.DateTime(),
            nullable=True,
            comment="最早可认领时间（自动重试退避），NULL 表示立即可认领",
        ),
    )


def downgrade() -> None:
    op.drop_column("execution_record", "not_before")
