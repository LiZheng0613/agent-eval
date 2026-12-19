"""静态多轮逐轮打分：turn_trace 新增 5 个轮次判分裂，judge_result 新增归属轮次列。

Revision ID: t6o7p8q9r0s1
Revises: s5n6o7p8q9r0
Create Date: 2026-12-19

本迁移只做可空列的在线添加（PostgreSQL 元数据级 DDL，无表重写、无需回填）：
- ``turn_trace``：``judge_score`` / ``judge_pass`` / ``dimension_scores`` /
  ``error_tags`` / ``judge_reason``（历史执行、SINGLE、DYNAMIC_MULTI 均为 NULL）；
- ``judge_result``：``turn_index``（静态多轮逐轮裁决归属 1..N；会话级/单轮为 NULL）。

列 comment 与 ORM 模型逐字对齐，保持 ``alembic check`` 零漂移。
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "t6o7p8q9r0s1"
down_revision: str | None = "s5n6o7p8q9r0"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.add_column(
        "turn_trace",
        sa.Column(
            "judge_score",
            sa.Float(),
            nullable=True,
            comment="轮次级裁判总分（0-100）",
        ),
    )
    op.add_column(
        "turn_trace",
        sa.Column(
            "judge_pass",
            sa.Boolean(),
            nullable=True,
            comment="轮次级综合通过判定（规则+裁判+红线）",
        ),
    )
    op.add_column(
        "turn_trace",
        sa.Column(
            "dimension_scores",
            sa.JSON(),
            nullable=True,
            comment="轮次级四维评分",
        ),
    )
    op.add_column(
        "turn_trace",
        sa.Column(
            "error_tags",
            sa.JSON(),
            nullable=True,
            comment="轮次级错误归因标签",
        ),
    )
    op.add_column(
        "turn_trace",
        sa.Column(
            "judge_reason",
            sa.Text(),
            nullable=True,
            comment="轮次级裁判归因说明",
        ),
    )
    op.add_column(
        "judge_result",
        sa.Column(
            "turn_index",
            sa.Integer(),
            nullable=True,
            comment="归属轮次（静态多轮逐轮裁决时为 1..N；会话级/单轮为 NULL）",
        ),
    )


def downgrade() -> None:
    op.drop_column("judge_result", "turn_index")
    op.drop_column("turn_trace", "judge_reason")
    op.drop_column("turn_trace", "error_tags")
    op.drop_column("turn_trace", "dimension_scores")
    op.drop_column("turn_trace", "judge_pass")
    op.drop_column("turn_trace", "judge_score")
