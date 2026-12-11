"""MCP / API 令牌支持持有人再次查看明文：新增加密密文列。

Revision ID: o1j2k3l4m5n6
Revises: n9h0i1j2k3l4
Create Date: 2026-12-11 20:30:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "o1j2k3l4m5n6"
down_revision: str | None = "n9h0i1j2k3l4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "sys_api_token",
        sa.Column(
            "token_ciphertext",
            sa.Text(),
            nullable=True,
            comment="签发时的加密明文（enc:v1:），仅供令牌持有人再次查看；历史令牌为空",
        ),
    )


def downgrade() -> None:
    op.drop_column("sys_api_token", "token_ciphertext")
