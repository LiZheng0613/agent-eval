"""add batch task run lease columns

Revision ID: a7d2e9c4b1f6
Revises: f3a1c9d6b2e7
Create Date: 2026-12-01 03:10:00.000000

Additive nullable columns only; no historical business fields are rewritten.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a7d2e9c4b1f6"
down_revision: str | None = "f3a1c9d6b2e7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "batch_task",
        sa.Column("run_token", sa.String(length=32), nullable=True),
    )
    op.add_column(
        "batch_task",
        sa.Column("run_lease_until", sa.DateTime(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("batch_task", "run_lease_until")
    op.drop_column("batch_task", "run_token")
