"""Phase 3：用例级抢占、租约与 QUEUED 队列索引。

Revision ID: d5b8f3a1c7e2
Revises: c4a7e2f9b1d3
Create Date: 2026-12-02

Expand-only 迁移：
* `execution_record` 新增 `claimed_by_worker_id` / `lease_until` /
  `reclaim_count` / `project_stage` 四列；
* 新增两个部分索引（QUEUED 抢占队列、RUNNING 租约扫描）；
* 存量执行按 `project.stage` 回填 `project_stage`，便于 Worker 单表抢占。

时间列统一使用 naive `DateTime`（R14），不引入 timezone-aware 列。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d5b8f3a1c7e2"
down_revision: str | None = "c4a7e2f9b1d3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "execution_record",
        sa.Column(
            "claimed_by_worker_id",
            sa.String(length=64),
            nullable=True,
            comment="当前抢占该用例的 Worker ID",
        ),
    )
    op.add_column(
        "execution_record",
        sa.Column(
            "lease_until",
            sa.DateTime(),
            nullable=True,
            comment="用例级租约到期时间（naive，R14）",
        ),
    )
    op.add_column(
        "execution_record",
        sa.Column(
            "reclaim_count",
            sa.Integer(),
            nullable=False,
            server_default="0",
            comment="孤儿回收次数；达到上限收口 WORKER_LOST",
        ),
    )
    op.add_column(
        "execution_record",
        sa.Column(
            "project_stage",
            sa.String(length=16),
            nullable=True,
            comment="冗余项目阶段 DEV/QA，支持单表抢占免 JOIN",
        ),
    )

    # 存量执行回填项目阶段（跨项目 UPDATE，迁移账号可写）。
    op.execute(
        sa.text(
            """
            UPDATE execution_record AS e
               SET project_stage = p.stage
              FROM project AS p
             WHERE p.id = e.project_id
               AND e.project_stage IS NULL
            """
        )
    )

    op.create_index(
        "ix_exec_claim_queue",
        "execution_record",
        ["project_stage", "id"],
        unique=False,
        postgresql_where=sa.text("status = 'QUEUED'"),
    )
    op.create_index(
        "ix_exec_lease_scan",
        "execution_record",
        ["status", "lease_until"],
        unique=False,
        postgresql_where=sa.text("status = 'RUNNING'"),
    )


def downgrade() -> None:
    op.drop_index("ix_exec_lease_scan", table_name="execution_record")
    op.drop_index("ix_exec_claim_queue", table_name="execution_record")
    op.drop_column("execution_record", "project_stage")
    op.drop_column("execution_record", "reclaim_count")
    op.drop_column("execution_record", "lease_until")
    op.drop_column("execution_record", "claimed_by_worker_id")
