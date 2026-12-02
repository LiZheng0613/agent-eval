"""补齐高频查询索引并同步 batch_task.retry_on_error 服务端默认值。

Revision ID: c8f4a2d9e1b3
Revises: a7d2e9c4b1f6
Create Date: 2026-12-02 10:25:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "c8f4a2d9e1b3"
down_revision = "a7d2e9c4b1f6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_fact_result_created",
        "fact_result",
        ["created_at"],
        unique=False,
        if_not_exists=True,
    )
    op.create_index(
        "ix_execution_case_id",
        "execution_record",
        ["case_id", "id"],
        unique=False,
        if_not_exists=True,
    )
    op.create_index(
        "ix_test_case_active_updated",
        "test_case",
        ["deleted_at", "updated_at", "id"],
        unique=False,
        if_not_exists=True,
    )
    op.create_index(
        "ix_test_case_sim_tpl",
        "test_case",
        ["simulator_template_id"],
        unique=False,
        if_not_exists=True,
    )
    op.create_index(
        "ix_test_case_judge_tpl",
        "test_case",
        ["judge_template_id"],
        unique=False,
        if_not_exists=True,
    )
    op.alter_column(
        "batch_task",
        "retry_on_error",
        existing_type=sa.Boolean(),
        server_default=sa.text("true"),
    )


def downgrade() -> None:
    op.alter_column(
        "batch_task",
        "retry_on_error",
        existing_type=sa.Boolean(),
        server_default=sa.text("false"),
    )
    op.drop_index("ix_test_case_judge_tpl", table_name="test_case", if_exists=True)
    op.drop_index("ix_test_case_sim_tpl", table_name="test_case", if_exists=True)
    op.drop_index("ix_test_case_active_updated", table_name="test_case", if_exists=True)
    op.drop_index("ix_execution_case_id", table_name="execution_record", if_exists=True)
    op.drop_index("ix_fact_result_created", table_name="fact_result", if_exists=True)
