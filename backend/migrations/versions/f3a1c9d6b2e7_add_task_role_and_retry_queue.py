"""add task role, start request marker and case retry queue

Revision ID: f3a1c9d6b2e7
Revises: b6d1e3f5a7c9
Create Date: 2026-11-30 21:30:00.000000

Changes:
- batch_task.task_role: PLAN (schedule config) / RUN (executable batch)
- batch_task.start_requested_at: distinguish "not started yet" from
  "start requested but process crashed before worker started"
- case_retry_request: durable single-case retry queue
- backfill legacy task_role only; existing business fields are not rewritten
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f3a1c9d6b2e7"
down_revision: str | None = "b6d1e3f5a7c9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "batch_task",
        sa.Column(
            "task_role",
            sa.String(length=8),
            nullable=True,
            comment="PLAN / RUN",
        ),
    )
    op.add_column(
        "batch_task",
        sa.Column(
            "start_requested_at",
            sa.DateTime(),
            nullable=True,
            comment="start request timestamp for crash recovery",
        ),
    )

    conn = op.get_bind()
    conn.execute(
        sa.text(
            """
            UPDATE batch_task
            SET task_role = CASE
                WHEN schedule_source_id IS NOT NULL THEN 'RUN'
                WHEN schedule_type = 'IMMEDIATE' THEN 'RUN'
                WHEN schedule_type IN ('DAILY', 'WEEKLY') THEN 'PLAN'
                WHEN schedule_type = 'SCHEDULED' AND status = 'SCHEDULED' THEN 'PLAN'
                WHEN schedule_type = 'SCHEDULED' AND last_run_at IS NULL THEN 'PLAN'
                WHEN schedule_type = 'SCHEDULED'
                     AND COALESCE(repeat_rounds, 1) > 1 THEN 'PLAN'
                ELSE 'RUN'
            END
            WHERE task_role IS NULL
            """
        )
    )

    op.alter_column(
        "batch_task",
        "task_role",
        nullable=False,
        server_default="RUN",
    )
    op.create_index(
        "ix_batch_task_role_status",
        "batch_task",
        ["task_role", "status"],
        unique=False,
    )

    op.create_table(
        "case_retry_request",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "task_id",
            sa.Integer(),
            sa.ForeignKey("batch_task.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("case_id", sa.Integer(), nullable=False),
        sa.Column(
            "status",
            sa.String(length=16),
            nullable=False,
            server_default="QUEUED",
            comment="QUEUED/RUNNING/DONE/ABORTED",
        ),
        sa.Column("requested_by", sa.String(length=64), nullable=True),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index(
        "ix_case_retry_task_status",
        "case_retry_request",
        ["task_id", "status", "id"],
        unique=False,
    )
    op.create_index(
        "ux_case_retry_active",
        "case_retry_request",
        ["task_id", "case_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('QUEUED', 'RUNNING')"),
    )


def downgrade() -> None:
    op.drop_index("ux_case_retry_active", table_name="case_retry_request")
    op.drop_index("ix_case_retry_task_status", table_name="case_retry_request")
    op.drop_table("case_retry_request")
    op.drop_index("ix_batch_task_role_status", table_name="batch_task")
    op.drop_column("batch_task", "start_requested_at")
    op.drop_column("batch_task", "task_role")
