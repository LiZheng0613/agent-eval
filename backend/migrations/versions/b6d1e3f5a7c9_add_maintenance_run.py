"""add maintenance run and cleanup indexes

Revision ID: b6d1e3f5a7c9
Revises: f2c8d6a4b9e1
Create Date: 2026-11-30 16:00:00.000000

支持调用链/执行记录/历史任务的数据清理：

- ``maintenance_run``：记录每次清理运行与统计，便于审计；
- ``execution_record(finished_at)``：按完成时间筛选过期执行；
- ``batch_task(updated_at)``：按最近变更时间筛选已停止的历史计划。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b6d1e3f5a7c9"
down_revision: str | None = "f2c8d6a4b9e1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "maintenance_run",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("job_name", sa.String(length=64), nullable=False),
        sa.Column("trigger_type", sa.String(length=16), nullable=False),
        sa.Column("operator", sa.String(length=64), nullable=True),
        sa.Column(
            "dry_run",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column(
            "status",
            sa.String(length=16),
            nullable=False,
            server_default="RUNNING",
        ),
        sa.Column("categories", sa.JSON(), nullable=True),
        sa.Column("stats", sa.JSON(), nullable=True),
        sa.Column(
            "started_at",
            sa.DateTime(),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
    )
    op.create_index(
        "ix_maintenance_run_started",
        "maintenance_run",
        ["started_at"],
    )
    op.create_index(
        "ix_maintenance_run_status",
        "maintenance_run",
        ["status", "started_at"],
    )
    # 已存在的执行/任务表可能很大，生产环境用并发建索引避免阻塞写入。
    with op.get_context().autocommit_block():
        op.create_index(
            "ix_execution_finished",
            "execution_record",
            ["finished_at"],
            postgresql_concurrently=True,
        )
        op.create_index(
            "ix_batch_task_updated",
            "batch_task",
            ["updated_at"],
            postgresql_concurrently=True,
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.drop_index(
            "ix_batch_task_updated",
            table_name="batch_task",
            postgresql_concurrently=True,
        )
        op.drop_index(
            "ix_execution_finished",
            table_name="execution_record",
            postgresql_concurrently=True,
        )
    op.drop_index("ix_maintenance_run_status", table_name="maintenance_run")
    op.drop_index("ix_maintenance_run_started", table_name="maintenance_run")
    op.drop_table("maintenance_run")
