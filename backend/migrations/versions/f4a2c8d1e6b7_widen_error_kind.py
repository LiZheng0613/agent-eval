"""WP-04 / P0-05 / P1-08：放宽 execution_record.error_kind 长度以承载细分错误分类。

Revision ID: f4a2c8d1e6b7
Revises: e3b1d7f5a9c2
Create Date: 2026-12-03 23:50:00.000000

背景：全 Must 事实无法验证时落 ``ERROR``，并以 ``error_kind`` 区分可重试的
``GRADING_UNVERIFIED`` / ``JUDGE_UNAVAILABLE`` 与不可重试的 ``CONTRACT_UNVERIFIED``，
均超过原 ``VARCHAR(16)`` 长度。Expand-only 迁移（放宽列长度），可安全回滚。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f4a2c8d1e6b7"
down_revision: str | None = "e3b1d7f5a9c2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.alter_column(
        "execution_record",
        "error_kind",
        existing_type=sa.String(length=16),
        type_=sa.String(length=64),
        existing_nullable=True,
        existing_comment="错误分类：ENV/BUSINESS，空表示无异常",
        comment=(
            "错误分类：ENV/LLM/BUSINESS/GRADING_UNVERIFIED/CONTRACT_UNVERIFIED/"
            "JUDGE_UNAVAILABLE，空表示无异常"
        ),
    )


def downgrade() -> None:
    # 收窄前先把超长分类归并到 LLM / BUSINESS，避免回滚时截断失败
    op.execute(
        sa.text(
            "UPDATE execution_record SET error_kind = 'LLM' "
            "WHERE error_kind IN ('GRADING_UNVERIFIED', 'JUDGE_UNAVAILABLE')"
        )
    )
    op.execute(
        sa.text(
            "UPDATE execution_record SET error_kind = 'BUSINESS' "
            "WHERE error_kind = 'CONTRACT_UNVERIFIED'"
        )
    )
    op.alter_column(
        "execution_record",
        "error_kind",
        existing_type=sa.String(length=64),
        type_=sa.String(length=16),
        existing_nullable=True,
    )
