"""add manual annotation to execution result

Revision ID: f2c8d6a4b9e1
Revises: e7b3c8f5a2d9
Create Date: 2026-11-30 10:00:00.000000

新增「执行结果人工标记」能力：执行完成后在单笔执行详情标记问题归属、
人工根因与说明，并记录标记人与时间。标记字段与判分器自动产出的
``root_cause`` 并存，不覆盖机器结论。

- execution_record.manual_issue_type：人工问题归属（CASE/SYSTEM/ENVIRONMENT/DATA/PROMPT/UNKNOWN）
- execution_record.manual_root_cause：人工根因（自由文本）
- execution_record.manual_note：人工标记说明
- execution_record.marked_by / marked_at：最近标记人与时间
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f2c8d6a4b9e1"
down_revision: str | None = "e7b3c8f5a2d9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "execution_record",
        sa.Column(
            "manual_issue_type",
            sa.String(length=16),
            nullable=True,
            comment="人工问题归属：CASE/SYSTEM/ENVIRONMENT/DATA/PROMPT/UNKNOWN",
        ),
    )
    op.add_column(
        "execution_record",
        sa.Column(
            "manual_root_cause",
            sa.String(length=300),
            nullable=True,
            comment="人工根因（自由文本）",
        ),
    )
    op.add_column(
        "execution_record",
        sa.Column(
            "manual_note",
            sa.Text(),
            nullable=True,
            comment="人工标记说明",
        ),
    )
    op.add_column(
        "execution_record",
        sa.Column(
            "marked_by",
            sa.String(length=64),
            nullable=True,
            comment="最近标记人",
        ),
    )
    op.add_column(
        "execution_record",
        sa.Column(
            "marked_at",
            sa.DateTime(),
            nullable=True,
            comment="最近标记时间",
        ),
    )


def downgrade() -> None:
    op.drop_column("execution_record", "marked_at")
    op.drop_column("execution_record", "marked_by")
    op.drop_column("execution_record", "manual_note")
    op.drop_column("execution_record", "manual_root_cause")
    op.drop_column("execution_record", "manual_issue_type")
