"""R-02：test_case 增加软删除前原状态，供回收站恢复还原。

Revision ID: n9h0i1j2k3l4
Revises: m8g9h0i1j2k3
Create Date: 2026-12-11
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "n9h0i1j2k3l4"
down_revision: str | None = "m8g9h0i1j2k3"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.add_column(
        "test_case",
        sa.Column(
            "deleted_from_status",
            sa.String(length=16),
            nullable=True,
            comment="软删除前的原状态（DRAFT/ACTIVE/DISABLED）",
        ),
    )


def downgrade() -> None:
    op.drop_column("test_case", "deleted_from_status")
