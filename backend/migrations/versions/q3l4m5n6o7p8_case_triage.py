"""批量任务处理视图：case_triage 与 case_triage_event。"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from agent_eval.db.rls import disable_rls, enable_strict_rls

revision: str = "q3l4m5n6o7p8"
down_revision: str | None = "o1j2k3l4m5n6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_RLS_TABLES = ("case_triage", "case_triage_event")


def upgrade() -> None:
    op.create_table(
        "case_triage",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("project_id", sa.Integer(), nullable=False),
        sa.Column("task_id", sa.Integer(), nullable=False),
        sa.Column("execution_id", sa.Integer(), nullable=False),
        sa.Column("case_id", sa.Integer(), nullable=False),
        sa.Column(
            "stage",
            sa.String(length=16),
            nullable=False,
            server_default="UNASSIGNED",
            comment="UNASSIGNED / IN_PROGRESS / PENDING_VERIFY / DONE / IGNORED",
        ),
        sa.Column("assignee", sa.String(length=64), nullable=True),
        sa.Column("case_owner", sa.String(length=64), nullable=True),
        sa.Column(
            "assign_source",
            sa.String(length=16),
            nullable=False,
            server_default="NONE",
            comment="OWNER / MANUAL / BALANCE / NONE",
        ),
        sa.Column(
            "auto_assigned", sa.Boolean(), nullable=False, server_default=sa.text("false")
        ),
        sa.Column(
            "priority",
            sa.String(length=4),
            nullable=False,
            server_default="P1",
            comment="P0 / P1 / P2",
        ),
        sa.Column("issue_type", sa.String(length=16), nullable=True),
        sa.Column("root_cause", sa.String(length=300), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("due_at", sa.DateTime(), nullable=True),
        sa.Column("closed_at", sa.DateTime(), nullable=True),
        sa.Column(
            "version", sa.Integer(), nullable=False, server_default="1", comment="乐观锁"
        ),
        sa.Column("created_by", sa.String(length=64), nullable=True),
        sa.Column("updated_by", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.text("now()")),
        sa.ForeignKeyConstraint(["project_id"], ["project.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["task_id"], ["batch_task.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["execution_id"], ["execution_record.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["case_id"], ["test_case.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("execution_id", name="uq_case_triage_execution"),
    )
    op.create_index("ix_case_triage_project_id", "case_triage", ["project_id"])
    op.create_index(
        "ix_case_triage_task_stage", "case_triage", ["project_id", "task_id", "stage"]
    )
    op.create_index(
        "ix_case_triage_task_assignee",
        "case_triage",
        ["project_id", "task_id", "assignee", "stage"],
    )
    op.create_index(
        "ix_case_triage_due",
        "case_triage",
        ["project_id", "task_id", "stage", "due_at"],
        postgresql_where=sa.text("closed_at IS NULL"),
    )
    op.create_index(
        "ix_execution_triage_latest",
        "execution_record",
        ["task_id", "status", "case_id", "id"],
    )

    op.create_table(
        "case_triage_event",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("project_id", sa.Integer(), nullable=False),
        sa.Column("triage_id", sa.Integer(), nullable=False),
        sa.Column("from_stage", sa.String(length=16), nullable=True),
        sa.Column("to_stage", sa.String(length=16), nullable=True),
        sa.Column("action", sa.String(length=32), nullable=False),
        sa.Column("actor", sa.String(length=64), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.text("now()")),
        sa.ForeignKeyConstraint(["project_id"], ["project.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["triage_id"], ["case_triage.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_case_triage_event_project_id", "case_triage_event", ["project_id"])
    op.create_index(
        "ix_case_triage_event_triage", "case_triage_event", ["triage_id", "created_at"]
    )

    for table in _RLS_TABLES:
        enable_strict_rls(op, table)


def downgrade() -> None:
    for table in _RLS_TABLES:
        disable_rls(op, table)
    op.drop_index("ix_case_triage_event_triage", table_name="case_triage_event")
    op.drop_index("ix_case_triage_event_project_id", table_name="case_triage_event")
    op.drop_table("case_triage_event")
    op.drop_index("ix_case_triage_due", table_name="case_triage")
    op.drop_index("ix_execution_triage_latest", table_name="execution_record")
    op.drop_index("ix_case_triage_task_assignee", table_name="case_triage")
    op.drop_index("ix_case_triage_task_stage", table_name="case_triage")
    op.drop_index("ix_case_triage_project_id", table_name="case_triage")
    op.drop_table("case_triage")
