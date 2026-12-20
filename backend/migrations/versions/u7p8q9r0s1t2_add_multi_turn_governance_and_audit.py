"""多轮评测治理与冷盘轨迹审计：test_case / execution_record / turn_trace 轻列扩展。

Revision ID: u7p8q9r0s1t2
Revises: t6o7p8q9r0s1
Create Date: 2026-12-20

本迁移仅做可空列与轻索引的在线添加（PostgreSQL 元数据级 DDL，零破坏、无需回填）：
- ``test_case``：``mt_domain`` / ``suite_track`` / ``pair_group_id`` / ``pair_polarity``；
- ``execution_record``：``first_error_turn`` / ``trajectory_flags``；
- ``turn_trace``：``checkpoint_result``。
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "u7p8q9r0s1t2"
down_revision: str | None = "t6o7p8q9r0s1"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.add_column(
        "test_case",
        sa.Column(
            "mt_domain",
            sa.String(length=24),
            nullable=True,
            comment="多轮能力域：CONVERGENCE / CONTEXT_KNOWLEDGE / STANCE_POLICY / TOOL_RETRIEVAL",
        ),
    )
    op.add_column(
        "test_case",
        sa.Column(
            "suite_track",
            sa.String(length=16),
            nullable=True,
            comment="双轨套件：REGRESSION（回归守门）/ CAPABILITY（能力爬坡）",
        ),
    )
    op.add_column(
        "test_case",
        sa.Column(
            "pair_group_id",
            sa.String(length=64),
            nullable=True,
            comment="成对防偏科组标识（同组关联正/反两条用例）",
        ),
    )
    op.add_column(
        "test_case",
        sa.Column(
            "pair_polarity",
            sa.String(length=16),
            nullable=True,
            comment="成对极性：POSITIVE（正向该做）/ NEGATIVE（反向不该做）",
        ),
    )
    op.create_index(
        "ix_test_case_project_mt_track",
        "test_case",
        ["project_id", "suite_track", "mt_domain"],
        unique=False,
    )
    op.create_index(
        "ix_test_case_project_pair_group",
        "test_case",
        ["project_id", "pair_group_id"],
        unique=False,
    )
    op.add_column(
        "execution_record",
        sa.Column(
            "first_error_turn",
            sa.Integer(),
            nullable=True,
            comment="多轮首次失守轮次（1..N）",
        ),
    )
    op.add_column(
        "execution_record",
        sa.Column(
            "trajectory_flags",
            sa.JSON(),
            nullable=True,
            comment="冷盘异步轨迹审计产出的风险标列表（如 STALE_CACHE_SUSPECT）",
        ),
    )
    op.add_column(
        "turn_trace",
        sa.Column(
            "checkpoint_result",
            sa.JSON(),
            nullable=True,
            comment="本轮在线检查点与冷盘异步轨迹审计结果",
        ),
    )


def downgrade() -> None:
    op.drop_column("turn_trace", "checkpoint_result")
    op.drop_column("execution_record", "trajectory_flags")
    op.drop_column("execution_record", "first_error_turn")
    op.drop_index("ix_test_case_project_pair_group", table_name="test_case")
    op.drop_index("ix_test_case_project_mt_track", table_name="test_case")
    op.drop_column("test_case", "pair_polarity")
    op.drop_column("test_case", "pair_group_id")
    op.drop_column("test_case", "suite_track")
    op.drop_column("test_case", "mt_domain")
